"""Port of src/app/api/salary/runs/[id]/payslips/send/__tests__/route.test.ts (22 cases).

The TS mocked the email service, the brand sender, the sandbox guard, hasCapability and rotateLinkForEmployee, and
queued the run, company, roster, switches and snapshot reads. Here the email service, the brand sender and the
capability answer are faked the same way; the run, roster, links, deliveries and the section snapshot are rows, and
the link is rotated for real (the case reads its hash back instead of a fixed token). The mailbox half
(send_digital_mailbox) and the usage gate are faked, as the TS did."""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.agent import service as agent_service
from api.mailer.brand_sender import BrandSender
from api.mailer.service import SendEmailOptions, SendEmailResult
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.salary.payslips import send as send_module
from api.salary.payslips import send_digital_mailbox
from api.salary.payslips.links import hash_payslip_token
from api.tests.banking.conftest import replica
from api.tests.ledger import owner_fakes as ledger_fakes
from api.tests.salary.conftest import anonymous, count, insert_employee, insert_run, insert_run_employee, row
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/salary/runs/{}/payslips/send"


@dataclass
class Brand:
  app_name: str
  domain: str


class FakeEmail:
  def __init__(self, result: SendEmailResult) -> None:
    self.result = result
    self.calls: list[SendEmailOptions] = []

  async def send_email(self, options: SendEmailOptions) -> SendEmailResult:
    self.calls.append(options)
    return self.result

  def is_configured(self) -> bool:
    return True


@dataclass
class World:
  email: FakeEmail
  sender: dict[str, Any]
  capability: dict[str, bool]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
  w = World(
    email=FakeEmail(SendEmailResult(success=True, message_id="msg-1")),
    sender={"value": BrandSender(from_name=None, from_address=None, reply_to=None, brand=None), "base": "https://app.example.test", "asked": []},
    capability={"email_send": True},
  )
  monkeypatch.setattr(send_module, "get_email_service", lambda: w.email)

  async def sender_for(company_id: Any) -> BrandSender:
    w.sender["asked"].append(company_id)
    return w.sender["value"]

  monkeypatch.setattr(send_module.brand_sender, "get_sender_for_company", sender_for)
  monkeypatch.setattr(send_module.brand_sender, "get_base_url_for_brand", lambda _brand: w.sender["base"])

  async def has_capability(_session: Any, _company: Any, key: str) -> bool:
    return w.capability.get(key, True)

  monkeypatch.setattr(send_module.capabilities, "has_capability", has_capability)
  ledger_fakes.fake_if_stubbed(monkeypatch, onboarding_service, "guard_sandbox", ledger_fakes.guard_sandbox)
  ledger_fakes.fake_if_stubbed(monkeypatch, agent_service, "session_failure_response", ledger_fakes.session_failure_response)
  return w


async def approved_run(session: AsyncSession, user: User, company: UUID, *, status: str = "approved", **run: Any) -> UUID:
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB', org_number = '5560000000' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE company_settings SET company_name = 'Ny Firma AB' WHERE company_id = :c"), {"c": company})
  return await insert_run(session, company, user.id, period_month=6, payment_date="2026-06-25", status=status, **run)


async def employee_on(session: AsyncSession, user: User, company: UUID, run_id: UUID, email: str | None) -> UUID:
  eid = await insert_employee(session, company, user.id, first_name="Anna", last_name="A", email=email)
  await insert_run_employee(session, company, run_id, eid)
  return eid


async def two_on(session: AsyncSession, user: User, company: UUID, run_id: UUID) -> tuple[UUID, UUID]:
  anna = await employee_on(session, user, company, run_id, "anna@example.test")
  bo = await insert_employee(session, company, user.id, personnummer="199001011002", first_name="Bo", last_name="B", email="bo@example.test")
  await insert_run_employee(session, company, run_id, bo)
  return anna, bo


async def deliveries(session: AsyncSession, run_id: UUID) -> list[Any]:
  return list((await session.execute(text("SELECT * FROM salary_payslip_deliveries WHERE salary_run_id = :r"), {"r": run_id})).mappings().all())


async def test_returns_401_when_unauthenticated(app: FastAPI, session: AsyncSession, user: User, company: UUID) -> None:
  run_id = await approved_run(session, user, company)
  assert (await anonymous(app, "POST", URL.format(run_id))).status_code == 401


async def test_refuses_to_send_for_a_sandbox_company(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World) -> None:
  # The demo ships a booked run: without this gate an anonymous visitor reaches the live mail provider.
  # is_sandbox is write-once (set at company creation): written here with the triggers off.
  async with replica(session):
    await session.execute(text("UPDATE company_settings SET is_sandbox = true WHERE company_id = :c"), {"c": company})
  run_id = await approved_run(session, user, company)
  await employee_on(session, user, company, run_id, "anna@example.test")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 403
  assert res.json()["sandbox_blocked"] is True
  assert world.email.calls == []


async def test_returns_403_when_the_company_lacks_the_email_send_capability(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
) -> None:
  world.capability["email_send"] = False
  run_id = await approved_run(session, user, company)
  res = await client.post(URL.format(run_id))
  assert res.status_code == 403
  assert res.json()["capability_blocked"] is True


async def test_returns_404_when_the_run_does_not_exist(client: httpx.AsyncClient, company: UUID, world: World) -> None:
  res = await client.post(URL.format("00000000-0000-0000-0000-000000000001"))
  assert res.status_code == 404
  assert res.json()["error"]["code"] == "SALARY_RUN_NOT_FOUND"


async def test_returns_400_for_a_draft_run(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World) -> None:
  run_id = await approved_run(session, user, company, status="draft")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 400
  assert res.json()["error"]["code"] == "SALARY_PAYSLIPS_SEND_INVALID_STATUS"


async def test_skips_employees_without_email_and_records_the_skip(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
) -> None:
  run_id = await approved_run(session, user, company)
  await employee_on(session, user, company, run_id, None)
  res = await client.post(URL.format(run_id))
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["sent"], data["skipped"], data["total"]) == (0, 1, 1)
  assert world.email.calls == []
  assert await count(session, "SELECT count(*) FROM salary_payslip_links WHERE salary_run_id = :r", r=run_id) == 0
  [skip] = await deliveries(session, run_id)
  assert (skip["status"], skip["email_address"], skip["error_message"]) == ("skipped", "(saknas)", "Anställd saknar e-postadress")


async def test_rotates_a_link_and_emails_a_url_never_an_attachment(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
) -> None:
  run_id = await approved_run(session, user, company)
  eid = await employee_on(session, user, company, run_id, "anna@example.test")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 200
  data = res.json()["data"]
  assert (data["sent"], data["skipped"]) == (1, 0)
  assert "errors" not in data
  link = (
    (await session.execute(text("SELECT * FROM salary_payslip_links WHERE salary_run_id = :r AND employee_id = :e"), {"r": run_id, "e": eid})).mappings().one()
  )
  assert link["user_id"] == user.id and link["company_id"] == company
  [mail] = world.email.calls
  assert mail.to == "anna@example.test"
  token = mail.html.split("https://app.example.test/payslip/")[1].split('"')[0]
  assert len(token) == 43 and hash_payslip_token(token) == link["token_hash"]
  assert mail.attachments == []
  # The current company name (company_settings.company_name), not the onboarding companies.name.
  assert "Ny Firma AB" in mail.subject
  [sent] = await deliveries(session, run_id)
  assert (sent["status"], sent["provider"], sent["provider_message_id"]) == ("sent", "resend", "msg-1")


async def test_sends_the_branded_payslip_mail(client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World) -> None:
  """WL-13: brand link base and brand sender."""
  world.sender["value"] = BrandSender(
    from_name="Siffra",
    from_address="noreply@post.siffra.se",
    reply_to="support@siffra.se",
    brand=Brand("Siffra", "app.siffra.se"),  # type: ignore[arg-type]
  )
  world.sender["base"] = "https://app.siffra.se"
  run_id = await approved_run(session, user, company)
  await employee_on(session, user, company, run_id, "anna@example.test")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 200
  assert world.sender["asked"] == [company]
  [mail] = world.email.calls
  assert "https://app.siffra.se/payslip/" in mail.html
  assert (mail.from_name, mail.from_address, mail.reply_to) == ("Siffra", "noreply@post.siffra.se", "support@siffra.se")


async def test_records_provider_failures_without_failing_the_whole_batch(
  client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
) -> None:
  world.email.result = SendEmailResult(success=False, error="rate limited")
  run_id = await approved_run(session, user, company)
  await employee_on(session, user, company, run_id, "anna@example.test")
  res = await client.post(URL.format(run_id))
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["sent"] == 0
  assert len(data["errors"]) == 1 and "rate limited" in data["errors"][0]
  [failed] = await deliveries(session, run_id)
  assert (failed["status"], failed["error_message"]) == ("failed", "rate limited")


class TestPayslipSectionsFixedAtFirstSend:
  async def test_writes_the_effective_sections_onto_the_run_before_the_first_email_once(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    # Employer cost hidden: the breakdown goes with it.
    await session.execute(
      text("UPDATE company_settings SET salary_payslip_show_employer_cost = false, salary_payslip_show_breakdown = true WHERE company_id = :c"),
      {"c": company},
    )
    run_id = await approved_run(session, user, company)
    await employee_on(session, user, company, run_id, "anna@example.test")
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200
    assert len(world.email.calls) == 1
    stored = await row(session, "salary_runs", run_id)
    assert (stored["payslip_show_employer_cost"], stored["payslip_show_breakdown"]) == (False, False)
    assert stored["payslip_sections_issued_at"] is not None
    # Only a run without a snapshot matches the update: a concurrent first send holding the run as it was before
    # (no snapshot) and other switches reads back what the winner stored instead of overwriting it.
    from api.salary.payslips.section_snapshot import issue_payslip_sections

    late = await issue_payslip_sections(
      session,
      company_id=company,
      run={"id": run_id, "status": "approved"},
      settings={"salary_payslip_show_employer_cost": True, "salary_payslip_show_breakdown": True},
    )
    assert late.ok
    assert (late.snapshot["payslip_show_employer_cost"], late.snapshot["payslip_show_breakdown"]) == (False, False)

  async def test_never_rewrites_the_snapshot_of_a_run_already_sent(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    from datetime import UTC, datetime

    issued_at = datetime(2026, 6, 24, 8, tzinfo=UTC)
    run_id = await approved_run(session, user, company, payslip_sections_issued_at=issued_at, payslip_show_employer_cost=True, payslip_show_breakdown=True)
    await session.execute(
      text("UPDATE company_settings SET salary_payslip_show_employer_cost = false, salary_payslip_show_breakdown = false WHERE company_id = :c"),
      {"c": company},
    )
    await employee_on(session, user, company, run_id, "anna@example.test")
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200
    assert len(world.email.calls) == 1
    stored = await row(session, "salary_runs", run_id)
    assert (stored["payslip_sections_issued_at"], stored["payslip_show_employer_cost"], stored["payslip_show_breakdown"]) == (issued_at, True, True)

  async def test_sends_nothing_when_the_switches_cannot_be_read(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    run_id = await approved_run(session, user, company)
    await employee_on(session, user, company, run_id, "anna@example.test")
    await session.execute(text("ALTER TABLE company_settings RENAME COLUMN salary_payslip_show_breakdown TO salary_payslip_show_breakdown_gone"))
    res = await client.post(URL.format(run_id))
    assert res.status_code == 500
    assert world.email.calls == []
    assert await count(session, "SELECT count(*) FROM salary_payslip_links WHERE salary_run_id = :r", r=run_id) == 0
    assert (await row(session, "salary_runs", run_id))["payslip_sections_issued_at"] is None

  async def test_does_not_issue_the_run_when_no_employee_has_an_email_address(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    run_id = await approved_run(session, user, company)
    await employee_on(session, user, company, run_id, None)
    res = await client.post(URL.format(run_id))
    assert res.status_code == 200
    assert (await row(session, "salary_runs", run_id))["payslip_sections_issued_at"] is None


@dataclass
class Mailbox:
  block: dict[str, Any] | None
  delivered: list[dict[str, Any]]
  sends: list[dict[str, Any]]
  gate: dict[str, Any] | None
  gate_calls: list[tuple[Any, str, int]]
  billed: set[str]


class TestDigitalMailboxChannel:
  @pytest.fixture
  def mailbox(self, monkeypatch: pytest.MonkeyPatch) -> Mailbox:
    m = Mailbox(block=None, delivered=[], sends=[], gate=None, gate_calls=[], billed=set())

    async def block(_session: Any, _company: Any, _provider: str) -> dict[str, Any] | None:
      return m.block

    async def deliver(_session: Any, **kwargs: Any) -> list[dict[str, Any]]:
      m.sends.append(kwargs)
      return m.delivered

    async def gate(_session: Any, company_id: Any, kind: str, *, requested: int = 1) -> dict[str, Any] | None:
      m.gate_calls.append((company_id, kind, requested))
      return m.gate

    monkeypatch.setattr(send_digital_mailbox, "payslip_mailbox_block", block)
    monkeypatch.setattr(send_digital_mailbox, "deliver_payslips_to_mailbox", deliver)
    monkeypatch.setattr(send_module.billing, "usage_gate_refusal", gate)
    monkeypatch.setattr(send_module.billing, "billed_usage_kinds", lambda: m.billed)
    return m

  async def test_stops_a_kivra_run_at_what_the_month_includes_counting_everyone_on_the_run(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World, mailbox: Mailbox
  ) -> None:
    mailbox.billed = {"kivra_send"}
    mailbox.gate = {
      "code": "USAGE_LIMIT_REACHED",
      "details": {"kind": "kivra_send", "period": "2026-11", "used": 0, "included": 0, "requested": 2, "unit_price_ore": 300},
      "messageSv": "Utskick till Kivra kostar 3,00 kr st och faktureras i efterskott.",
    }
    run_id = await approved_run(session, user, company)
    await two_on(session, user, company, run_id)
    res = await client.post(URL.format(run_id), json={"channel": "kivra"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert (error["code"], error["details"]["included"], error["details"]["unit_price_ore"]) == ("USAGE_LIMIT_REACHED", 0, 300)
    assert error["message"] == mailbox.gate["messageSv"]
    assert mailbox.gate_calls == [(company, "kivra_send", 2)]
    assert mailbox.sends == []
    assert world.email.calls == []

  async def test_never_asks_the_gate_about_a_channel_that_is_not_billed(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World, mailbox: Mailbox
  ) -> None:
    mailbox.billed = {"kivra_send"}
    run_id = await approved_run(session, user, company)
    eid = await employee_on(session, user, company, run_id, "anna@example.test")
    mailbox.delivered = [{"employee_id": str(eid), "status": "sent", "error": None}]
    assert (await client.post(URL.format(run_id), json={"channel": "billo"})).status_code == 200
    assert mailbox.gate_calls == []
    assert len(mailbox.sends) == 1

  async def test_returns_400_for_an_unknown_channel(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World) -> None:
    run_id = await approved_run(session, user, company)
    for body in (b'{"channel": "fax"}', b'{"channel": null}', b"[]"):
      res = await client.post(URL.format(run_id), content=body)
      assert res.status_code == 400
      assert res.json()["error"]["details"] == {"field": "channel"}

  async def test_refuses_a_mailbox_channel_whose_sending_is_not_active_saying_where_it_stands(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World, mailbox: Mailbox
  ) -> None:
    message = "Utskick via Billo är påslaget men väntar på att Billo godkänner det: företaget skickar redan via Billo."
    mailbox.block = {"code": "DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", "details": {"state": "pending"}, "messageSv": message, "messageEn": "Waits for Billo."}
    run_id = await approved_run(session, user, company)
    res = await client.post(URL.format(run_id), json={"channel": "billo"})
    assert res.status_code == 409
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("DIGITAL_MAILBOX_SENDING_NOT_ACTIVE", {"channel": "billo", "state": "pending"})
    assert error["message"] == message
    assert mailbox.sends == []

  async def test_sends_to_the_mailbox_first_and_emails_a_link_only_to_whoever_it_did_not_reach(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World, mailbox: Mailbox
  ) -> None:
    run_id = await approved_run(session, user, company)
    anna, bo = await two_on(session, user, company, run_id)
    mailbox.delivered = [
      {"employee_id": str(anna), "status": "sent", "error": None},
      {"employee_id": str(bo), "status": "failed", "error": "provider down"},
    ]
    res = await client.post(URL.format(run_id), json={"channel": "billo"})
    assert res.status_code == 200
    assert (res.json()["data"]["sent"], res.json()["data"]["total"]) == (2, 2)
    [asked] = mailbox.sends
    assert (asked["company_id"], asked["user_id"], asked["provider"], asked["salary_run_id"]) == (company, user.id, "billo", str(run_id))
    assert asked["period"] == {"year": 2026, "month": 6, "paymentDate": "2026-06-25"}
    # The personnummer the mailbox is addressed by is read for this channel only.
    assert all(e["employee"]["personnummer"] for e in asked["employees"])
    assert [m.to for m in world.email.calls] == ["bo@example.test"]


class TestEmployeeIds:
  """crm#1658: hourly staff paid early in the month and monthly staff on the 26th each get theirs on their own payout day."""

  async def test_emails_only_the_named_employee_and_rotates_only_their_link(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    run_id = await approved_run(session, user, company)
    _anna, bo = await two_on(session, user, company, run_id)
    res = await client.post(URL.format(run_id), json={"employee_ids": [str(bo)]})
    assert res.status_code == 200
    assert (res.json()["data"]["sent"], res.json()["data"]["total"]) == (1, 1)
    assert [m.to for m in world.email.calls] == ["bo@example.test"]
    links = (await session.execute(text("SELECT employee_id FROM salary_payslip_links WHERE salary_run_id = :r"), {"r": run_id})).scalars().all()
    assert list(links) == [bo]

  async def test_without_employee_ids_still_emails_everyone_on_the_run(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    run_id = await approved_run(session, user, company)
    await two_on(session, user, company, run_id)
    res = await client.post(URL.format(run_id), json={})
    assert res.status_code == 200
    assert (res.json()["data"]["sent"], res.json()["data"]["total"]) == (2, 2)
    assert len(world.email.calls) == 2

  async def test_refuses_an_id_not_on_the_run_sending_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, world: World
  ) -> None:
    run_id = await approved_run(session, user, company)
    anna, _bo = await two_on(session, user, company, run_id)
    stranger = "33333333-3333-4333-8333-333333333333"
    res = await client.post(URL.format(run_id), json={"employee_ids": [str(anna), stranger]})
    assert res.status_code == 400
    error = res.json()["error"]
    assert (error["code"], error["details"]) == ("SALARY_PAYSLIPS_EMPLOYEE_NOT_ON_RUN", {"employee_ids": [stranger]})
    assert world.email.calls == []
    assert await count(session, "SELECT count(*) FROM salary_payslip_links WHERE salary_run_id = :r", r=run_id) == 0

  @pytest.mark.parametrize(
    "ids", [pytest.param([], id="empty"), pytest.param(["emp-1"], id="no uuid"), pytest.param("11111111-1111-4111-8111-111111111111", id="no array")]
  )
  async def test_returns_400_on_malformed_employee_ids(self, client: httpx.AsyncClient, company: UUID, world: World, ids: Any) -> None:
    # Before the run is read: an unknown run id does not turn it into a 404.
    res = await client.post(URL.format("00000000-0000-0000-0000-000000000001"), json={"employee_ids": ids})
    assert res.status_code == 400
    assert (res.json()["error"]["code"], res.json()["error"]["details"]["field"]) == ("VALIDATION_ERROR", "employee_ids")
    assert world.email.calls == []
