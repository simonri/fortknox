"""Port of src/app/api/koppla/__tests__/routes.test.ts (18): the signatory link's token routes. The links are real
bank_connect_invites rows, the requests carry no session, and the bank feed service and the payments verification are
faked as the TS mocked them. maxDuration 800 has no counterpart (test_open_payments_routes pins the keep-alive)."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from api.common.token_rate_limit import create_token_rate_limiter
from api.companies import capabilities
from api.models.user import User
from api.tests.banking.bank_feed_fakes import CONNECTION, SIGNER_HEADERS, AsyncSpy, anonymous_client, ctx_ids, install, ok, refused
from api.tests.banking.conftest import insert_bank_connection
from api.transactions import bank_feed_door, bank_feed_invite_route, bank_feed_request_return, bank_feed_service
from api.transactions.bank_feed_invites import generate_invite_token
from api.transactions.payments import order_availability
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PNR = "199001011239"
SERVICE = (
  "list_bank_feed_banks",
  "get_bank_feed_bank_details",
  "get_bank_feed_connection",
  "start_bank_feed_consent",
  "poll_bank_feed_consent",
  "restart_bank_feed_consent",
  "select_bank_feed_accounts",
  "sync_bank_feed_connection",
  "disconnect_bank_feed_connection",
)


@pytest_asyncio.fixture
async def public(app: FastAPI) -> Any:
  async for client in anonymous_client(app):
    client.headers.update(SIGNER_HEADERS)
    yield client


@pytest.fixture(autouse=True)
def service(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
  monkeypatch.setattr(bank_feed_invite_route, "general_limiter", create_token_rate_limiter(max=60, window_ms=600_000))
  monkeypatch.setattr(bank_feed_invite_route, "poll_limiter", create_token_rate_limiter(max=900, window_ms=600_000))
  monkeypatch.setattr(capabilities, "require_capability", AsyncSpy(None))
  monkeypatch.setattr(bank_feed_request_return, "return_origin_for", AsyncSpy("https://app.accounted.se"))
  return install(monkeypatch, bank_feed_service, *SERVICE, answer=ok({"ok": "yes"}))


@pytest.fixture(autouse=True)
def payments(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
  answer = ok({"status": "invalid", "valid_until": None})
  return install(monkeypatch, order_availability, "get_company_payment_verification", "start_company_payment_verification", answer=answer)


async def insert_link(session: AsyncSession, company: UUID, user: User, **columns: Any) -> str:
  token, token_hash = generate_invite_token()
  values = {
    "company_id": company,
    "created_by": user.id,
    "token_hash": token_hash,
    "offer_payments": True,
    "expires_at": datetime.now(UTC) + timedelta(days=7),
    **columns,
  }
  await session.execute(text(f"INSERT INTO bank_connect_invites ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"), values)
  return token


async def link_row(session: AsyncSession) -> dict[str, Any]:
  return dict((await session.execute(text("SELECT consumed_at, connection_id FROM bank_connect_invites"))).mappings().one())


class TestRefusesWhatIsNotALiveLink:
  async def test_answers_404_for_a_malformed_token_without_reading_the_database(
    self, public: httpx.AsyncClient, service: dict[str, AsyncSpy], monkeypatch: pytest.MonkeyPatch
  ) -> None:
    resolve = AsyncSpy()
    monkeypatch.setattr(bank_feed_invite_route, "resolve_invite_token", resolve)
    res = await public.get("/koppla/short/banks")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    assert resolve.calls == []
    assert service["list_bank_feed_banks"].calls == []

  async def test_answers_404_for_an_unknown_token_and_looks_it_up_by_hash_never_by_the_clear_token(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    stored = (await session.execute(text("SELECT token_hash FROM bank_connect_invites"))).scalar_one()
    assert stored == hashlib.sha256(token.encode()).hexdigest()
    res = await public.get(f"/koppla/{'y' * 43}/banks")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
    assert service["list_bank_feed_banks"].calls == []

  async def test_answers_404_for_an_expired_token(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user, created_at=datetime.now(UTC) - timedelta(days=8), expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert (await public.get(f"/koppla/{token}/banks")).status_code == 404
    assert service["list_bank_feed_banks"].calls == []

  async def test_answers_404_for_a_consumed_token_on_the_opening_routes_but_keeps_the_follow_up_routes_open_for_two_hours(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user, consumed_at=datetime.now(UTC) - timedelta(minutes=1))
    one = f"/koppla/{token}/connections/{CONNECTION}"
    assert (await public.post(f"/koppla/{token}/connections", json={"bic": "SWEDSESS", "method": "qr", "personal_number": PNR})).status_code == 404
    assert (await public.post(f"{one}/select", json={"accounts": [{"uid": "A", "enabled": True}]})).status_code == 404
    assert service["start_bank_feed_consent"].calls == []
    assert service["select_bank_feed_accounts"].calls == []

    assert (await public.post(f"{one}/poll", json={"personal_number": PNR})).status_code == 200
    assert (await public.post(f"{one}/sync", json={"personal_number": PNR})).status_code == 200
    assert (await public.get(f"/koppla/{token}/verification")).status_code == 200

    await session.execute(text("UPDATE bank_connect_invites SET consumed_at = now() - interval '3 hours'"))
    assert (await public.post(f"{one}/poll", json={"personal_number": PNR})).status_code == 404

  async def test_answers_429_past_60_requests_per_token_in_ten_minutes(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    token = await insert_link(session, company, user)
    for _ in range(60):
      assert (await public.get(f"/koppla/{token}/banks")).status_code == 200
    res = await public.get(f"/koppla/{token}/banks")
    assert res.status_code == 429
    assert res.json()["error"]["code"] == "RATE_LIMITED"
    # The consent poll has its own budget: the general limit does not starve it.
    assert (await public.post(f"/koppla/{token}/connections/{CONNECTION}/poll", json={"personal_number": PNR})).status_code == 200


class TestActsAsTheSenderForTheCompanyTheLinkNames:
  async def test_get_banks_delegates_with_the_links_company_and_sender(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    service["list_bank_feed_banks"].answer = ok({"banks": [{"bic": "SWEDSESS", "name": "Swedbank"}]})
    res = await public.get(f"/koppla/{token}/banks")
    assert res.status_code == 200
    assert len(res.json()["data"]["banks"]) == 1
    assert ctx_ids(service["list_bank_feed_banks"].last[0]) == (company, user.id)

  async def test_get_banks_answers_403_when_the_door_is_closed_for_the_company(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    service["list_bank_feed_banks"].answer = refused("OPEN_BANKING_NOT_AVAILABLE", details={"reason": "not_in_pilot"})
    res = await public.get(f"/koppla/{token}/banks")
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "OPEN_BANKING_NOT_AVAILABLE"

  async def test_post_connections_requires_the_typed_personnummer_and_passes_the_signers_ip_and_user_agent(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    start = service["start_bank_feed_consent"]
    assert (await public.post(f"/koppla/{token}/connections", json={"bic": "SWEDSESS", "method": "qr"})).status_code == 400
    assert start.calls == []

    start.answer = ok({"connection_id": CONNECTION, "attempt": {"authorisation_id": "a"}})
    body = {"bic": "SWEDSESS", "method": "qr", "personal_number": "19900101-1239", "account_context": "private"}
    res = await public.post(f"/koppla/{token}/connections", json=body)
    assert res.status_code == 200
    assert res.json()["data"]["connection_id"] == CONNECTION
    assert ctx_ids(start.last[0]) == (company, user.id)
    # The return page is always this link: a bank that signs on its own page comes back to /koppla/<token>.
    assert start.last[1] == {
      "bic": "SWEDSESS",
      "method": "qr",
      "affiliatedAspspId": None,
      "accountContext": "private",
      "replaceConnectionId": None,
      "returnTo": "koppla",
      "returnOrigin": "https://app.accounted.se",
      "returnToken": token,
      "signer": {"personalNumber": "19900101-1239", "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0", "lookupOnFile": False},
    }

  async def test_post_connections_holds_the_firmatecknare_to_the_bank_the_link_names_and_passes_the_connection_to_replace(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    replaced = await insert_bank_connection(session, company, user.id)
    token = await insert_link(session, company, user, bic="SWEDSESS", replace_connection_id=replaced)
    res = await public.post(f"/koppla/{token}/connections", json={"bic": "NDEASESS", "method": "qr", "personal_number": PNR})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "VALIDATION_ERROR"
    assert service["start_bank_feed_consent"].calls == []

    # A switch (an Enable Banking row) or a renewal (an Open Payments row): the service tells them apart.
    await public.post(f"/koppla/{token}/connections", json={"bic": "SWEDSESS", "method": "redirect", "personal_number": PNR})
    sent = service["start_bank_feed_consent"].last[1]
    assert (sent["bic"], sent["method"], sent["replaceConnectionId"]) == ("SWEDSESS", "redirect", str(replaced))

  async def test_get_bank_answers_the_banks_details_for_the_firmatecknares_flow(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    details = service["get_bank_feed_bank_details"]
    details.answer = ok({"bic": "SWEDSESS", "affiliates": [{"id": "08999", "name": "Sparbanken Nord"}]})
    res = await public.get(f"/koppla/{token}/banks/swedsess")
    assert res.status_code == 200
    assert len(res.json()["data"]["affiliates"]) == 1
    assert details.last[0].company_id == company
    assert details.last[1] == "SWEDSESS"
    assert (await public.get(f"/koppla/{token}/banks/nope")).status_code == 400

  async def test_start_restart_and_poll_carry_the_firmatecknares_own_nordea_logon_id_and_no_key_without_one(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    one = f"/koppla/{token}/connections/{CONNECTION}"
    body = {"bic": "NDEASESS", "method": "redirect", "personal_number": PNR, "psu_authoriser_id": "firmatecknare-1"}
    await public.post(f"/koppla/{token}/connections", json=body)
    signer = service["start_bank_feed_consent"].last[1]["signer"]
    assert (signer["psuAuthoriserId"], signer["lookupOnFile"]) == ("firmatecknare-1", False)
    # The second signatory types their own on the restart that starts their BankID.
    await public.post(f"{one}/restart", json={"method": "redirect", "personal_number": "198501011234", "psu_authoriser_id": "second-signer"})
    signer = service["restart_bank_feed_consent"].last[1]["signer"]
    assert (signer["personalNumber"], signer["psuAuthoriserId"]) == ("198501011234", "second-signer")
    await public.post(f"{one}/poll", json={"personal_number": "198501011234", "psu_authoriser_id": "second-signer"})
    assert service["poll_bank_feed_consent"].last[1]["signer"]["psuAuthoriserId"] == "second-signer"
    await public.post(f"{one}/poll", json={"personal_number": "198501011234"})
    assert "psuAuthoriserId" not in service["poll_bank_feed_consent"].last[1]["signer"]

  async def test_poll_restart_and_sync_require_the_typed_personnummer_and_never_look_the_senders_up(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    one = f"/koppla/{token}/connections/{CONNECTION}"
    poll, restart, sync = service["poll_bank_feed_consent"], service["restart_bank_feed_consent"], service["sync_bank_feed_connection"]
    for suffix in ("/poll", "/restart", "/sync", "/select"):
      assert (await public.post(f"/koppla/{token}/connections/nope{suffix}", json={"personal_number": PNR})).status_code == 404
    # Without a typed number the call names nobody: refused before the service, never the sender's number on file.
    bare = await public.post(f"{one}/poll")
    assert bare.status_code == 400
    assert bare.json()["error"]["code"] == "BANK_CONSENT_PERSONAL_NUMBER_REQUIRED"
    assert poll.calls == []
    await public.post(f"{one}/poll", json={"personal_number": PNR})
    signer = {"personalNumber": PNR, "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0", "lookupOnFile": False}
    assert poll.last[0].company_id == company
    assert poll.last[1] == {"connectionId": CONNECTION, "signer": signer}
    assert (await public.post(f"{one}/restart", json={"method": "same_device"})).status_code == 400
    await public.post(f"{one}/restart", json={"method": "same_device", "personal_number": PNR})
    assert restart.last[1] == {
      "connectionId": CONNECTION,
      "method": "same_device",
      "returnTo": "koppla",
      "returnOrigin": "https://app.accounted.se",
      "returnToken": token,
      "signer": signer,
    }
    assert (await public.post(f"{one}/sync")).status_code == 400
    assert sync.calls == []
    await public.post(f"{one}/sync", json={"personal_number": PNR})
    assert sync.last[1] == {"connectionId": CONNECTION, "signer": signer}
    await public.get(one)
    assert service["get_bank_feed_connection"].last[1] == CONNECTION

  async def test_post_select_saves_the_selection_and_marks_the_link_consumed_with_the_connection(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    connection = await insert_bank_connection(session, company, user.id, status="pending_selection")
    select = service["select_bank_feed_accounts"]
    select.answer = ok({"connection": {"connection_id": str(connection)}, "sync": {"imported": 3, "duplicates": 0}, "sync_pending": False})
    res = await public.post(
      f"/koppla/{token}/connections/{connection}/select",
      json={"accounts": [{"uid": "A", "enabled": True, "ledger_account": "1930"}], "personal_number": PNR},
    )
    assert res.status_code == 200
    assert res.json()["data"]["sync"]["imported"] == 3
    assert ctx_ids(select.last[0]) == (company, user.id)
    sent = select.last[1]
    assert (sent["connectionId"], sent["signer"]["personalNumber"]) == (str(connection), PNR)
    assert sent["accounts"] == [{"uid": "A", "enabled": True, "ledgerAccount": "1930"}]
    assert (sent["returnTo"], sent["returnToken"]) == ("koppla", token)
    row = await link_row(session)
    assert row["connection_id"] == connection
    assert row["consumed_at"] is not None

  async def test_post_select_stands_when_the_link_cannot_be_marked_consumed(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    """Fortknox: the TS's caught consumeInvite failure, here the foreign key of a connection that is not there."""
    token = await insert_link(session, company, user)
    res = await public.post(f"/koppla/{token}/connections/{CONNECTION}/select", json={"accounts": [{"uid": "A", "enabled": True}]})
    assert res.status_code == 200
    assert await link_row(session) == {"consumed_at": None, "connection_id": None}

  async def test_post_select_leaves_the_link_open_when_the_service_refuses(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    connection = await insert_bank_connection(session, company, user.id, status="pending_selection")
    service["select_bank_feed_accounts"].answer = refused("BANK_CONSENT_NOT_READY")
    res = await public.post(f"/koppla/{token}/connections/{connection}/select", json={"accounts": [{"uid": "A", "enabled": True}]})
    assert res.status_code >= 400
    assert await link_row(session) == {"consumed_at": None, "connection_id": None}

  async def test_delete_removes_only_a_half_made_attempt_never_a_live_connection(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, service: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    live = await insert_bank_connection(session, company, user.id)
    assert (await public.delete(f"/koppla/{token}/connections/{live}")).status_code == 404
    assert service["disconnect_bank_feed_connection"].calls == []
    pending = await insert_bank_connection(session, company, user.id, status="pending")
    assert (await public.delete(f"/koppla/{token}/connections/{pending}")).status_code == 200
    assert service["disconnect_bank_feed_connection"].last[0].company_id == company
    assert service["disconnect_bank_feed_connection"].last[1] == str(pending)

  async def test_the_verification_routes_answer_only_for_a_link_that_offers_payments(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, payments: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user, offer_payments=False)
    for res in (await public.get(f"/koppla/{token}/verification"), await public.post(f"/koppla/{token}/verification/start")):
      assert res.status_code == 403
      assert res.json()["error"]["code"] == "PAYMENTS_UNAVAILABLE"
    assert payments["get_company_payment_verification"].calls == []

    offered = await insert_link(session, company, user)
    start = payments["start_company_payment_verification"]
    start.answer = ok({"url": "https://verify.example/form"})
    res = await public.post(f"/koppla/{offered}/verification/start")
    assert res.status_code == 200
    assert res.json()["data"]["url"] == "https://verify.example/form"
    assert len(start.calls) == 1
    assert ctx_ids(start.last[0]) == (company, user.id)

  async def test_the_verification_status_asks_the_provider_again_only_when_the_page_polls_with_refresh(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, payments: dict[str, AsyncSpy]
  ) -> None:
    token = await insert_link(session, company, user)
    read = payments["get_company_payment_verification"]
    read.answer = ok({"status": "invalid", "state": "form_open"})
    await public.get(f"/koppla/{token}/verification")
    assert read.calls[-1][1] == {"refresh": False}
    res = await public.get(f"/koppla/{token}/verification?refresh=1")
    assert res.json()["data"]["state"] == "form_open"
    assert read.calls[-1][1] == {"refresh": True}


class TestThePageOfTheLink:
  """The server half of src/app/koppla/[token]/page.tsx, which no Accounted test covered."""

  @pytest.fixture(autouse=True)
  def door(self, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    door = AsyncSpy({"ok": True, "connect": object()})
    monkeypatch.setattr(bank_feed_door, "open_bank_feed_door", door)
    return door

  async def test_answers_404_for_an_unknown_an_expired_and_a_consumed_link(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    now = datetime.now(UTC)
    expired = await insert_link(session, company, user, created_at=now - timedelta(days=8), expires_at=now - timedelta(seconds=1))
    consumed = await insert_link(session, company, user, consumed_at=now - timedelta(minutes=1))
    for token in ("y" * 43, expired, consumed):
      assert (await public.get(f"/koppla/{token}/page")).status_code == 404

  async def test_says_when_the_company_is_not_switched_on(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, door: AsyncSpy
  ) -> None:
    door.answer = {"ok": False, "reason": "not_in_pilot"}
    res = await public.get(f"/koppla/{await insert_link(session, company, user)}/page")
    assert res.status_code == 200
    assert res.json() == {"data": {"status": "not_switched_on"}}
    assert ctx_ids(door.last[0]) == (company, user.id)

  @pytest.mark.parametrize(("entity_type", "sole_trader"), [("enskild_firma", True), ("aktiebolag", False)])
  async def test_describes_a_link_for_a_new_connection(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, entity_type: str, sole_trader: bool
  ) -> None:
    await session.execute(text("UPDATE companies SET name = 'Bolaget', entity_type = :e WHERE id = :c"), {"e": entity_type, "c": company})
    token = await insert_link(session, company, user, bic="SWEDSESS", offer_payments=False)
    assert (await public.get(f"/koppla/{token}/page")).json()["data"] == {
      "status": "ok",
      "company_name": "Bolaget",
      "requester": "Bolaget",
      "sole_trader": sole_trader,
      "mode": "new",
      "bic": "SWEDSESS",
      "replace": None,
      "offer_payments": False,
    }

  async def test_names_the_connection_the_link_replaces_and_falls_back_to_its_bank(
    self, public: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User
  ) -> None:
    replaced = await insert_bank_connection(session, company, user.id, bank_name="SEB")
    await session.execute(text("UPDATE bank_connections SET bic = 'ESSESESS' WHERE id = :id"), {"id": replaced})
    token = await insert_link(session, company, user, replace_connection_id=replaced)
    page = (await public.get(f"/koppla/{token}/page")).json()["data"]
    assert (page["mode"], page["bic"]) == ("switch", "ESSESESS")
    assert page["replace"] == {"connection_id": str(replaced), "bank_name": "SEB"}
