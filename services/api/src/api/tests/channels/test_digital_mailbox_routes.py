"""Ports of src/app/api/digital-mailboxes/__tests__/route.test.ts and [provider]/{receive,sync}/__tests__/route.test.ts, with cases for
the representative and send routes, which the TS did not test. As there, the provider flows (connect.ts, company-mailbox.ts, receive.ts)
are replaced; the gates and the digital_mailbox_connections rows are the real ones."""

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.models.user import User
from api.notifications.digital_mailboxes import company_mailbox, connect, connections, providers, receive
from api.tests.invoicing.conftest import set_role
from api.tests.invoicing.test_collections_routes import Recorded
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ROOT = "/digital-mailboxes"
BILLO_BODY = {"email": "anna@example.test", "phone": "070-123 45 67"}
IDENTITY = {
  "companyId": "c",
  "name": "Exempel AB",
  "orgNumber": "5560125790",
  "addressLine1": "Storgatan 1",
  "postalCode": "111 22",
  "city": "Stockholm",
  "isSandbox": False,
}


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


@pytest.fixture
def stand_in(monkeypatch: pytest.MonkeyPatch) -> Any:
  def patch(module: Any, name: str, answer: Any = None) -> Recorded:
    recorded = Recorded(answer)
    monkeypatch.setattr(module, name, recorded)
    return recorded

  return patch


def code(res: httpx.Response) -> str:
  return str(res.json()["error"]["code"])


@pytest_asyncio.fixture
async def kivra(session: AsyncSession, company: UUID, user: User) -> connections.Connection:
  """The company's Kivra row, waiting for its activation."""
  patch = {"receive_state": "pending", "receive_connected_by": user.id, "receive_connected_at": "2026-10-19T10:00:00Z", "account_ref": "ck"}
  return await connections.upsert_connection(session, company, "kivra", patch)


class TestAuthentication:
  @pytest.mark.parametrize(
    ("method", "path"),
    [
      ("GET", ""),
      ("POST", "/kivra/receive"),
      ("DELETE", "/kivra/receive"),
      ("GET", "/billo/representative"),
      ("POST", "/kivra/send"),
      ("DELETE", "/kivra/send"),
      ("POST", "/kivra/sync"),
    ],
  )
  async def test_returns_401_when_unauthenticated(self, app: FastAPI, method: str, path: str) -> None:
    assert (await anonymous(app, method, ROOT + path)).status_code == 401

  @pytest.mark.usefixtures("company")
  @pytest.mark.parametrize(
    ("method", "path"),
    [
      ("POST", "/fax/receive"),
      ("DELETE", "/fax/receive"),
      ("GET", "/kivra/representative"),
      ("POST", "/fax/send"),
      ("DELETE", "/fax/send"),
      ("POST", "/fax/sync"),
    ],
  )
  async def test_returns_404_for_an_unknown_provider(self, client: httpx.AsyncClient, method: str, path: str) -> None:
    res = await client.request(method, ROOT + path)
    assert (res.status_code, code(res)) == (404, "DIGITAL_MAILBOX_UNKNOWN_PROVIDER")

  @pytest.mark.parametrize(
    ("method", "path"),
    [("POST", "/kivra/receive"), ("DELETE", "/kivra/receive"), ("GET", "/billo/representative"), ("POST", "/kivra/send"), ("DELETE", "/kivra/send")],
  )
  async def test_returns_403_for_a_member_who_is_not_an_admin(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, stand_in: Any, method: str, path: str
  ) -> None:
    await set_role(session, company, user.id, "member")
    names = ("connect_kivra_receive", "disconnect_receive", "billo_representative_preview", "activate_sending", "deactivate_sending")
    called = [stand_in(connect, name) for name in names]
    assert (await client.request(method, ROOT + path)).status_code == 403
    assert all(not recorded.calls for recorded in called)

  async def test_a_viewer_may_not_read_the_mailbox_now(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await client.post(f"{ROOT}/kivra/sync")).status_code == 403


class TestList:
  @pytest.fixture(autouse=True)
  def availability(self, monkeypatch: pytest.MonkeyPatch) -> None:
    configured = {"kivra": {"receiver": object(), "sender": object()}, "billo": {"receiver": object(), "sender": None}}
    monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: configured)
    monkeypatch.setattr(providers.settings, "DIGITAL_MAILBOX_COMPANY_IDS", "*")

  @pytest.fixture
  def match(self, stand_in: Any) -> Recorded:
    return stand_in(company_mailbox, "kivra_company_mailbox_for_company", "has")

  async def test_answers_what_each_provider_can_do_and_its_connection_without_asking_kivra_about_the_company(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, match: Recorded
  ) -> None:
    meta = {"billo_address": {"line1": "Box 1"}, "sender_request": {"ref": "r1", "status": "pending"}}
    patch = {"receive_state": "active", "account_ref": "partner-1", "mailbox_ref": "enrolment-1", "receive_connected_at": "2026-10-19T10:00:00Z"}
    await connections.upsert_connection(session, company, "billo", {**patch, "provider_meta": meta})
    res = await client.get(ROOT)
    assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store")
    assert res.json()["data"]["providers"] == {
      "kivra": {"available": {"receive": True, "send": True}, "connection": None},
      "billo": {
        "available": {"receive": True, "send": False},
        "connection": {
          "provider": "billo",
          "receive_state": "active",
          "receive_connected_at": "2026-10-19T10:00:00+00:00",
          "last_synced_at": None,
          "send_state": "off",
          "send_activated_at": None,
          "send_request": "pending",
          "last_error": None,
          "last_error_at": None,
          "postal_address": {"line1": "Box 1"},
        },
      },
    }
    assert match.calls == []

  async def test_leaves_out_another_companys_connection(self, client: httpx.AsyncClient, session: AsyncSession, user: User, match: Recorded) -> None:
    other = await make_company(session, user)
    await connections.upsert_connection(session, other, "billo", {"receive_state": "active", "account_ref": "partner-1", "mailbox_ref": "enrolment-1"})
    await make_company(session, user)
    assert (await client.get(ROOT)).json()["data"]["providers"]["billo"]["connection"] is None

  async def test_adds_whether_the_company_has_a_mailbox_at_kivra_when_the_caller_asks_for_it(
    self, client: httpx.AsyncClient, company: UUID, match: Recorded
  ) -> None:
    answered = (await client.get(f"{ROOT}?company_mailbox=1")).json()["data"]["providers"]
    assert answered["kivra"]["company_mailbox"] == "has"
    assert "company_mailbox" not in answered["billo"]
    assert match.calls == [((company, None), {})]

  async def test_leaves_the_field_out_when_the_question_is_moot(self, client: httpx.AsyncClient, company: UUID, match: Recorded) -> None:
    match.answer = None
    assert "company_mailbox" not in (await client.get(f"{ROOT}?company_mailbox=1")).json()["data"]["providers"]["kivra"]


class TestReceive:
  async def test_starts_a_kivra_connection_and_hands_back_the_onboarding_link_never_the_provider_keys(
    self, client: httpx.AsyncClient, stand_in: Any, company: UUID, user: User, kivra: connections.Connection
  ) -> None:
    url = "https://sandbox-accounts.kivra.com/register/company/accounted"
    connected = stand_in(connect, "connect_kivra_receive", {"ok": True, "data": {"connection": kivra, "onboardingUrl": url}})
    res = await client.post(f"{ROOT}/kivra/receive")
    assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store")
    data = res.json()["data"]
    assert data["onboarding_url"] == url
    assert (data["connection"]["provider"], data["connection"]["receive_state"]) == ("kivra", "pending")
    assert not {"account_ref", "mailbox_ref", "tenant_ref", "provider_meta"} & data["connection"].keys()
    assert connected.calls == [((), {"company_id": company, "user_id": user.id})]

  @pytest.mark.usefixtures("company")
  @pytest.mark.parametrize(
    ("body", "fields"),
    [
      ({"email": "anna@example.test", "phone": "call me"}, ["phone"]),
      ({"email": "not an address", "phone": "1"}, ["email", "phone"]),
      ({}, ["email", "phone"]),
      ([], [""]),
    ],
  )
  async def test_returns_400_for_a_billo_request_without_a_usable_phone_number(
    self, client: httpx.AsyncClient, stand_in: Any, body: Any, fields: list[str]
  ) -> None:
    connected = stand_in(connect, "connect_billo_receive")
    res = await client.post(f"{ROOT}/billo/receive", json=body)
    assert (res.status_code, code(res), res.json()["error"]["details"]) == (400, "VALIDATION_ERROR", {"fields": fields})
    assert connected.calls == []

  @pytest.mark.usefixtures("company")
  @pytest.mark.parametrize(("content", "fields"), [("", ["email", "phone"]), ("  ", ["email", "phone"]), ("{not json", [""])])
  async def test_an_empty_body_names_no_field_and_one_that_is_not_json_is_refused_whole(
    self, client: httpx.AsyncClient, content: str, fields: list[str]
  ) -> None:
    res = await client.post(f"{ROOT}/billo/receive", content=content)
    assert (res.status_code, res.json()["error"]["details"]) == (400, {"fields": fields})

  async def test_creates_the_billo_mailbox_with_the_phone_in_e164_and_maps_a_refusal(
    self, client: httpx.AsyncClient, stand_in: Any, company: UUID, user: User
  ) -> None:
    connected = stand_in(connect, "connect_billo_receive", {"ok": False, "code": "DIGITAL_MAILBOX_BANKID_REQUIRED"})
    res = await client.post(f"{ROOT}/billo/receive", json=BILLO_BODY)
    assert (res.status_code, code(res)) == (403, "DIGITAL_MAILBOX_BANKID_REQUIRED")
    representative = {"email": "anna@example.test", "phone": "+46701234567"}
    assert connected.calls == [((), {"company_id": company, "user_id": user.id, "representative": representative})]

  async def test_answers_the_new_billo_mailbox_without_an_onboarding_link(
    self, client: httpx.AsyncClient, stand_in: Any, session: AsyncSession, company: UUID
  ) -> None:
    row = await connections.upsert_connection(session, company, "billo", {"receive_state": "active", "account_ref": "partner-1", "mailbox_ref": "enrolment-1"})
    stand_in(connect, "connect_billo_receive", {"ok": True, "data": row})
    data = (await client.post(f"{ROOT}/billo/receive", json=BILLO_BODY)).json()["data"]
    assert (data["connection"]["receive_state"], data["onboarding_url"]) == ("active", None)

  async def test_disconnects(self, client: httpx.AsyncClient, stand_in: Any, company: UUID, kivra: connections.Connection) -> None:
    ended = stand_in(connect, "disconnect_receive", {**kivra, "receive_state": "ended"})
    res = await client.delete(f"{ROOT}/kivra/receive")
    assert (res.status_code, res.json()["data"]["connection"]["receive_state"]) == (200, "ended")
    assert ended.calls == [((), {"company_id": company, "provider": "kivra"})]
    ended.answer = None
    assert (await client.delete(f"{ROOT}/kivra/receive")).json() == {"data": {"connection": None}}

  @pytest.mark.usefixtures("company")
  async def test_a_provider_that_refuses_the_disconnect_is_answered_without_its_text(self, client: httpx.AsyncClient, stand_in: Any) -> None:
    stand_in(connect, "disconnect_receive", RuntimeError("billo said: secret"))
    res = await client.delete(f"{ROOT}/billo/receive")
    assert (res.status_code, code(res)) == (502, "DIGITAL_MAILBOX_PROVIDER_FAILED")
    assert "secret" not in res.text


class TestRepresentative:
  async def test_shows_the_admin_and_the_company_as_billo_will_get_them(self, client: httpx.AsyncClient, stand_in: Any, company: UUID, user: User) -> None:
    preview = stand_in(connect, "billo_representative_preview", {"name": "Anna Exempel", "hasBankIdPersonnummer": True})
    identity = stand_in(connect, "load_company_identity", IDENTITY)
    res = await client.get(f"{ROOT}/billo/representative")
    assert (res.status_code, res.headers["cache-control"]) == (200, "private, no-store")
    assert res.json()["data"] == {
      "representative": {"name": "Anna Exempel", "has_bankid": True, "email": user.email},
      "company": {
        "name": "Exempel AB",
        "org_number": "5560125790",
        "address_line1": "Storgatan 1",
        "postal_code": "111 22",
        "city": "Stockholm",
      },
    }
    assert (preview.calls, identity.calls) == ([((user.id,), {})], [((company,), {})])
    identity.answer = None
    assert (await client.get(f"{ROOT}/billo/representative")).json()["data"]["company"] is None


class TestSend:
  async def test_registers_the_company_as_a_sender_and_maps_a_refusal(
    self, client: httpx.AsyncClient, stand_in: Any, company: UUID, user: User, kivra: connections.Connection
  ) -> None:
    activated = stand_in(connect, "activate_sending", {"ok": True, "data": {**kivra, "send_state": "active", "tenant_ref": "tenant-1"}})
    res = await client.post(f"{ROOT}/kivra/send")
    assert (res.status_code, res.json()["data"]["connection"]["send_state"]) == (200, "active")
    assert "tenant-1" not in res.text
    assert activated.calls == [((), {"company_id": company, "user_id": user.id, "provider": "kivra"})]
    activated.answer = {"ok": False, "code": "DIGITAL_MAILBOX_SENDER_ELSEWHERE"}
    res = await client.post(f"{ROOT}/kivra/send")
    assert (res.status_code, code(res)) == (409, "DIGITAL_MAILBOX_SENDER_ELSEWHERE")

  async def test_stops_sending(self, client: httpx.AsyncClient, stand_in: Any, company: UUID, kivra: connections.Connection) -> None:
    stopped = stand_in(connect, "deactivate_sending", {**kivra, "send_state": "ended"})
    res = await client.delete(f"{ROOT}/billo/send")
    assert (res.status_code, res.json()["data"]["connection"]["send_state"]) == (200, "ended")
    assert stopped.calls == [((), {"company_id": company, "provider": "billo"})]


class TestSync:
  @pytest.fixture(autouse=True)
  def configured(self, monkeypatch: pytest.MonkeyPatch, stand_in: Any) -> None:
    self.kivra = {"receiver": object(), "config": {}}
    monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: {"kivra": self.kivra})
    self.identity = stand_in(connect, "load_company_identity", IDENTITY)
    self.activate = stand_in(connect, "activate_pending_kivra")
    self.sync = stand_in(receive, "sync_connection", {"filed": 2, "already": 0, "noFile": 0, "failed": 0, "more": False})

  async def test_answers_why_a_waiting_kivra_connection_is_held_back_without_reading_the_mailbox(
    self, client: httpx.AsyncClient, kivra: connections.Connection
  ) -> None:
    self.activate.answer = {"ok": False, "code": "DIGITAL_MAILBOX_NOT_SIGNATORY"}
    res = await client.post(f"{ROOT}/kivra/sync")
    assert (res.status_code, code(res)) == (403, "DIGITAL_MAILBOX_NOT_SIGNATORY")
    assert self.activate.calls[0][0][:3] == (self.kivra, kivra, "5560125790")
    assert self.sync.calls == []

  async def test_answers_not_connected_while_kivra_does_not_list_the_company_yet(self, client: httpx.AsyncClient, kivra: connections.Connection) -> None:
    self.activate.answer = {"ok": True, "data": None}
    res = await client.post(f"{ROOT}/kivra/sync")
    assert (res.status_code, code(res), res.json()["error"]["details"]) == (409, "DIGITAL_MAILBOX_NOT_CONNECTED", {"state": "pending"})

  async def test_reads_the_mailbox_once_the_waiting_connection_is_activated(self, client: httpx.AsyncClient, user: User, kivra: connections.Connection) -> None:
    active = {**kivra, "receive_state": "active", "account_ref": "ck"}
    self.activate.answer = {"ok": True, "data": active}
    res = await client.post(f"{ROOT}/kivra/sync")
    assert (res.status_code, res.json()["data"]["filed"]) == (200, 2)
    actor = {"type": "user", "user_id": str(user.id), "label": "Kivra"}
    assert self.sync.calls == [((), {"connection": active, "receiver": self.kivra["receiver"], "actor": actor})]

  @pytest.mark.usefixtures("company")
  async def test_answers_a_company_without_a_connection_and_a_provider_without_credentials(self, client: httpx.AsyncClient) -> None:
    res = await client.post(f"{ROOT}/kivra/sync")
    assert (res.status_code, res.json()["error"]["details"]) == (409, {"state": "off"})
    assert code(await client.post(f"{ROOT}/billo/sync")) == "DIGITAL_MAILBOX_NOT_CONFIGURED"
    assert self.activate.calls == self.sync.calls == []

  @pytest.mark.parametrize(
    ("error", "refusal"),
    [(receive.InboxUnavailableError("no owner"), "DIGITAL_MAILBOX_INBOX_UNAVAILABLE"), (RuntimeError("secret"), "DIGITAL_MAILBOX_PROVIDER_FAILED")],
  )
  async def test_maps_a_reading_that_failed(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, error: Exception, refusal: str) -> None:
    await connections.upsert_connection(session, company, "kivra", {"receive_state": "active", "account_ref": str(uuid4())})
    self.sync.answer = error
    res = await client.post(f"{ROOT}/kivra/sync")
    assert code(res) == refusal
    assert "secret" not in res.text
    assert self.activate.calls == []
