"""Port of src/lib/digital-mailboxes/__tests__/sender-request.test.ts, against real rows: a company that already sends through Kivra via
another service. Kivra answers the sender registration 409, Fortknox asks for access to the existing sender, and sending switches on
when Kivra accepts, from the admin's switch or the cron."""

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from api.models.user import User
from api.notifications.digital_mailboxes import connect, connections, providers
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.tests.fixtures.pg import insert_user
from api.tests.invoicing.conftest import upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

type Registration = dict[str, str]
type Answer = Registration | Exception

LOG: Any = structlog.get_logger("test")
READ_AT = "2026-11-01T00:00:00Z"
ACCEPTED = {"status": "active", "tenantRef": "tk-other"}
PENDING = {"status": "pending", "requestRef": "req-1"}


class Sender:
  """A sender client without access requests to follow up (Billo's)."""

  def __init__(self) -> None:
    self.registration: Answer = {"status": "pending", "requestRef": "req-2"}
    self.registered: list[dict[str, str]] = []

  async def register_sender(self, company: dict[str, str]) -> Registration:
    self.registered.append(company)
    if isinstance(self.registration, Exception):
      raise self.registration
    return self.registration


class KivraSender(Sender):
  def __init__(self) -> None:
    super().__init__()
    self.requests: list[Answer] = []
    self.checked: list[str] = []
    self.while_answering: Callable[[], Awaitable[Any]] | None = None

  async def check_sender_request(self, ref: str) -> Registration:
    self.checked.append(ref)
    if self.while_answering:
      await self.while_answering()
    answered = self.requests.pop(0)
    if isinstance(answered, Exception):
      raise answered
    return answered


@pytest.fixture(autouse=True)
def configured(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
  configured: dict[str, Any] = {}
  monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: configured)
  monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", "*")
  return configured


@pytest.fixture
def kivra(configured: dict[str, Any]) -> KivraSender:
  sender = KivraSender()
  configured["kivra"] = {"receiver": None, "sender": sender, "config": {}}
  return sender


async def selling_company(session: AsyncSession, user: User) -> UUID:
  company_id = await make_company(session, user, active=False)
  await upsert_settings(session, company_id, user.id, company_name=" Säljare AB ", org_number="442005-9208")
  return company_id


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await selling_company(session, user)


def request_of(user_id: UUID, status: str = "pending") -> dict[str, Any]:
  return {"ref": "req-1", "status": status, "requested_at": "2026-11-19T13:00:00Z", "requested_by": str(user_id)}


async def written_earlier(session: AsyncSession, company_id: UUID, request: dict[str, Any] | None = None) -> connections.Connection:
  """The company's Kivra row, last written before this transaction."""
  meta = {"failing_since": None, **({"sender_request": request} if request else {})}
  patch = {"receive_state": "active", "account_ref": str(uuid4()), "provider_meta": meta, "updated_at": READ_AT}
  return await connections.upsert_connection(session, company_id, "kivra", patch)


async def current(session: AsyncSession, company_id: UUID) -> connections.Connection:
  row = await connections.get_connection(session, company_id, "kivra")
  assert row is not None
  return row


async def switch_on(session: AsyncSession, company_id: UUID, user_id: UUID, provider: Any = "kivra") -> connect.ConnectOutcome:
  return await connect.activate_sending(session, company_id=company_id, user_id=user_id, provider=provider, log=LOG)


class TestActivateSending:
  """For a company that is a Kivra sender through another service."""

  async def test_records_the_access_request_and_answers_it_as_waiting_with_sending_still_off(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    await written_earlier(session, company)
    kivra.registration = PENDING
    outcome = await switch_on(session, company, user.id)
    assert outcome["ok"] is True
    summary = connections.summarise_connection(outcome["data"])
    assert (summary["send_state"], summary["send_request"]) == ("off", "pending")
    meta = (await current(session, company))["provider_meta"]
    requested_at = meta["sender_request"].pop("requested_at")
    assert requested_at.endswith("Z")
    assert meta == {"failing_since": None, "sender_request": {"ref": "req-1", "status": "pending", "requested_by": str(user.id)}}

  async def test_asks_about_the_waiting_request_instead_of_making_a_new_one_and_switches_sending_on_when_kivra_accepted(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    await written_earlier(session, company, request_of(uuid4()))
    kivra.requests = [ACCEPTED]
    outcome = await switch_on(session, company, user.id)
    assert (kivra.registered, kivra.checked) == ([], ["req-1"])
    row = await current(session, company)
    assert outcome == {"ok": True, "data": row}
    assert (row["send_state"], row["tenant_ref"], row["send_activated_by"]) == ("active", "tk-other", str(user.id))
    assert row["send_activated_at"] is not None
    assert row["provider_meta"] == {"failing_since": None}
    # An active sender is answered as it is.
    assert await switch_on(session, company, user.id) == outcome
    assert (kivra.registered, kivra.checked) == ([], ["req-1"])

  async def test_keeps_the_time_the_request_was_first_made_while_it_waits(self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender) -> None:
    await written_earlier(session, company, request_of(user.id))
    kivra.requests = [PENDING]
    await switch_on(session, company, user.id)
    assert (await current(session, company))["provider_meta"]["sender_request"]["requested_at"] == "2026-11-19T13:00:00Z"

  async def test_refuses_with_the_rejection_not_a_failure_to_retry_and_records_it_for_the_row(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    await written_earlier(session, company, request_of(user.id))
    kivra.requests = [{"status": "rejected", "requestRef": "req-1"}]
    assert await switch_on(session, company, user.id) == {"ok": False, "code": "DIGITAL_MAILBOX_SENDER_REQUEST_REJECTED"}
    row = await current(session, company)
    assert (row["send_state"], row["provider_meta"]["sender_request"]["status"]) == ("off", "rejected")

  async def test_makes_a_new_request_after_a_rejection_so_a_company_can_try_again(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    await written_earlier(session, company, request_of(user.id, "rejected"))
    await switch_on(session, company, user.id)
    assert (kivra.registered, kivra.checked) == ([{"orgNumber": "4420059208", "name": "Säljare AB"}], [])
    request = (await current(session, company))["provider_meta"]["sender_request"]
    assert (request["ref"], request["status"]) == ("req-2", "pending")
    assert request["requested_at"] != "2026-11-19T13:00:00Z"

  async def test_refuses_a_conflict_kivra_would_not_take_a_request_for_as_standing_not_retryable(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    before = await written_earlier(session, company)
    kivra.registration = DigitalMailboxApiError("kivra", "conflict", "tenant access request answered 403", 403, "sender_elsewhere")
    outcome = await switch_on(session, company, user.id)
    assert outcome == {"ok": False, "code": "DIGITAL_MAILBOX_SENDER_ELSEWHERE", "reason": "tenant access request answered 403"}
    assert await current(session, company) == before

  async def test_keeps_a_conflict_that_is_not_kivra_refusing_the_access_request_a_failure_to_retry(
    self, session: AsyncSession, company: UUID, user: User, configured: dict[str, Any]
  ) -> None:
    sender = Sender()
    sender.registration = DigitalMailboxApiError("billo", "conflict", "tenant registration answered 409", 409)
    configured["billo"] = {"receiver": None, "sender": sender, "config": {}}
    assert (await switch_on(session, company, user.id, "billo"))["code"] == "DIGITAL_MAILBOX_PROVIDER_FAILED"

  async def test_still_answers_kivra_being_down_as_a_failure_to_retry(self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender) -> None:
    kivra.registration = DigitalMailboxApiError("kivra", "unavailable", "tenant registration answered 503", 503)
    assert (await switch_on(session, company, user.id))["code"] == "DIGITAL_MAILBOX_PROVIDER_FAILED"

  @pytest.mark.parametrize(
    ("columns", "code"), [({"org_number": None}, "DIGITAL_MAILBOX_ORG_NUMBER_MISSING"), ({"is_sandbox": True}, "DIGITAL_MAILBOX_SANDBOX")]
  )
  async def test_refuses_the_demo_company_and_one_without_an_org_number(
    self, session: AsyncSession, user: User, kivra: KivraSender, columns: dict[str, Any], code: str
  ) -> None:
    company = await make_company(session, user, active=False)
    await upsert_settings(session, company, user.id, **{"company_name": "Demo AB", "org_number": "4420059208", **columns})
    assert await switch_on(session, company, user.id) == {"ok": False, "code": code}
    assert kivra.registered == []


class TestDeactivateSending:
  async def test_drops_a_waiting_request_so_an_acceptance_later_does_not_switch_sending_on(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    read = await written_earlier(session, company, request_of(user.id))

    # The cron records an acceptance between this read and the write: sending is switched off again.
    async def get_connection(*_: Any) -> connections.Connection:
      await connections.update_connection(session, read, {"send_state": "active", "tenant_ref": "tk-other", "provider_meta": {}})
      return read

    monkeypatch.setattr(connections, "get_connection", get_connection)
    connection = await connect.deactivate_sending(session, company_id=company, provider="kivra")
    assert connection is not None
    assert (connection["send_state"], connection["provider_meta"]) == ("off", {"failing_since": None})
    assert connections.summarise_connection(connection)["send_request"] is None

  async def test_ends_an_active_sender_and_leaves_any_other_row_as_it_is(self, session: AsyncSession, company: UUID) -> None:
    async def switch_off() -> connections.Connection | None:
      return await connect.deactivate_sending(session, company_id=company, provider="kivra")

    assert await switch_off() is None
    row = await written_earlier(session, company)
    assert await switch_off() == row
    await connections.update_connection(session, row, {"send_state": "active", "tenant_ref": "tk"})
    ended = await switch_off()
    assert ended is not None
    assert (ended["send_state"], ended["tenant_ref"]) == ("ended", "tk")


def summary(**counts: int) -> dict[str, Any]:
  return {"checked": 0, "activated": 0, "rejected": 0, "deferred": 0, **counts, "errors": []}


class TestCheckPendingSenderRequests:
  """The cron."""

  async def test_switches_sending_on_for_an_accepted_request_in_the_name_of_the_admin_who_asked(
    self, session: AsyncSession, company: UUID, kivra: KivraSender
  ) -> None:
    admin = await insert_user(session)
    await written_earlier(session, company, request_of(admin))
    kivra.requests = [ACCEPTED]
    assert await connect.check_pending_sender_requests(session, log=LOG) == summary(checked=1, activated=1)
    row = await current(session, company)
    assert (row["send_state"], row["tenant_ref"], row["send_activated_by"]) == ("active", "tk-other", str(admin))
    assert row["provider_meta"] == {"failing_since": None}

  async def test_records_a_rejection(self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender) -> None:
    await written_earlier(session, company, request_of(user.id))
    kivra.requests = [{"status": "rejected", "requestRef": "req-1"}]
    assert await connect.check_pending_sender_requests(session, log=LOG) == summary(checked=1, rejected=1)
    assert (await current(session, company))["provider_meta"]["sender_request"] == request_of(user.id, "rejected")

  async def test_does_not_switch_sending_on_when_the_admin_switched_it_off_while_kivra_answered(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    await written_earlier(session, company, request_of(user.id))
    kivra.requests = [ACCEPTED]
    kivra.while_answering = lambda: connect.deactivate_sending(session, company_id=company, provider="kivra")
    assert await connect.check_pending_sender_requests(session, log=LOG) == summary(checked=1)
    assert (await current(session, company))["send_state"] == "off"

  async def test_leaves_a_request_kivra_has_not_decided_untouched_and_keeps_going_past_one_that_fails(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    others = [company, await selling_company(session, user)]
    before = [await written_earlier(session, one, request_of(user.id)) for one in others]
    kivra.requests = [DigitalMailboxApiError("kivra", "unavailable", "tenant access request status answered 503", 503), PENDING]
    checked = await connect.check_pending_sender_requests(session, log=LOG)
    assert (checked["checked"], checked["activated"]) == (2, 0)
    [error] = checked["errors"]
    assert error["companyId"] in [str(one) for one in others]
    assert (error["provider"], error["reason"]) == ("kivra", "tenant access request status answered 503")
    assert [await current(session, one) for one in others] == before

  async def test_a_registration_the_database_refuses_is_an_error_and_the_next_request_is_still_recorded(
    self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender
  ) -> None:
    for one in (company, await selling_company(session, user)):
      await written_earlier(session, one, request_of(user.id))
    kivra.requests = [{"status": "active", "tenantRef": "x" * 129}, ACCEPTED]
    checked = await connect.check_pending_sender_requests(session, log=LOG)
    assert (checked["checked"], checked["activated"], len(checked["errors"])) == (2, 1, 1)

  async def test_leaves_the_requests_past_its_time_budget_to_the_next_run(self, session: AsyncSession, company: UUID, user: User, kivra: KivraSender) -> None:
    for one in (company, await selling_company(session, user)):
      await written_earlier(session, one, request_of(user.id))
    kivra.requests = [PENDING, PENDING]
    # The clock moves one millisecond per reading: the deadline passes after the first request.
    clock = iter(range(10))
    checked = await connect.check_pending_sender_requests(session, log=LOG, budget_ms=1, now_ms=lambda: next(clock))
    assert checked == summary(checked=1, deferred=1)
    assert len(kivra.checked) == 1

  async def test_does_not_read_the_database_when_no_provider_can_follow_a_request_up(self, configured: dict[str, Any]) -> None:
    configured["kivra"] = {"receiver": None, "sender": Sender(), "config": {}}
    unread: Any = None
    assert await connect.check_pending_sender_requests(unread, log=LOG) == summary()
