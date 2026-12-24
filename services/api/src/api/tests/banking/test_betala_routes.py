"""Port of src/app/api/betala/__tests__/routes.test.ts (20): the payment signing link's token routes. The links are real
payment_signing_links rows over real payment orders, the requests carry no session, and the signing service is faked as the
TS mocked it."""

import hashlib
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from api.common.token_rate_limit import create_token_rate_limiter
from api.companies import trusted_origin
from api.models.user import User
from api.tests.banking.bank_feed_fakes import SIGNER_HEADERS, AsyncSpy, anonymous_client, ctx_ids, install, ok, refused
from api.tests.banking.conftest import insert_cash_account
from api.tests.banking.payment_order_seed import insert_order, insert_signing
from api.transactions.bank_feed_invites import generate_invite_token
from api.transactions.payments import order_signing, order_signing_link_route, order_switched_on
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PN = "199001011239"
SIGNER = {"personalNumber": PN, "ipAddress": "203.0.113.9", "userAgent": "Browser/1.0", "lookupOnFile": False}
ORIGIN = "https://app.accounted.se"
SIGNING = ("start_payment_signing", "poll_payment_signing", "restart_payment_signing", "start_second_signature")


def view(status: str, batch_id: UUID, **fields: Any) -> Any:
  return ok({"batch_id": str(batch_id), "status": status, "challenge": None, "failure_code": None, "step": None, "orders": [], **fields})


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, client: httpx.AsyncClient, account: UUID) -> None:
    self.session, self.company, self.user, self.client, self.account = session, company, user, client, account
    self.orders: list[str] = []

  async def order(self, day: int, status: str = "approved", **kwargs: Any) -> str:
    return await insert_order(self.session, self.company, self.user.id, self.account, day=day, status=status, **kwargs)

  async def link(self, **columns: Any) -> str:
    """A link over two orders (approved unless self.orders was set)."""
    if not self.orders:
      self.orders = [await self.order(20), await self.order(21)]
    token, token_hash = generate_invite_token()
    values = {
      "company_id": self.company,
      "created_by": self.user.id,
      "token_hash": token_hash,
      "recipient_email": "anna@example.se",
      "note": "Oktober",
      "order_ids": [UUID(i) for i in self.orders],
      "total_amount": 1475,
      "currency": "SEK",
      "expires_at": datetime.now(UTC) + timedelta(hours=72),
      **columns,
    }
    await self.session.execute(text("DELETE FROM payment_signing_links"))
    await self.session.execute(
      text(f"INSERT INTO payment_signing_links ({', '.join(values)}) VALUES ({', '.join(f':{k}' for k in values)})"),
      values,
    )
    return token

  async def signing(self, status: str = "awaiting_signature") -> UUID:
    return await insert_signing(self.session, self.company, self.user.id, status)

  async def row(self) -> dict[str, Any]:
    return dict((await self.session.execute(text("SELECT batch_id, consumed_at, token_hash FROM payment_signing_links"))).mappings().one())

  async def start(self, token: str, **body: Any) -> httpx.Response:
    return await self.client.post(f"/betala/{token}/signing", json={"method": "qr", "personal_number": PN, **body})

  async def poll(self, token: str, signing: Any, **body: Any) -> httpx.Response:
    return await self.client.post(f"/betala/{token}/signing/{signing}/poll", json={"personal_number": PN, **body})

  async def restart(self, token: str, signing: Any, **body: Any) -> httpx.Response:
    return await self.client.post(f"/betala/{token}/signing/{signing}/restart", json={"method": "qr", "personal_number": PN, **body})


def code(res: httpx.Response) -> tuple[int, str]:
  return res.status_code, res.json()["error"]["code"]


@pytest_asyncio.fixture
async def world(app: FastAPI, session: AsyncSession, company: UUID, user: User) -> Any:
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB' WHERE id = :c"), {"c": company})
  await session.execute(text("UPDATE profiles SET full_name = 'Karin Byråsson' WHERE id = :u"), {"u": user.id})
  account = await insert_cash_account(session, company, ledger_account="1930")
  async for client in anonymous_client(app):
    client.headers.update(SIGNER_HEADERS)
    yield World(session, company, user, client, account)


@pytest.fixture(autouse=True)
def signing(monkeypatch: pytest.MonkeyPatch) -> dict[str, AsyncSpy]:
  monkeypatch.setattr(order_signing_link_route, "general_limiter", create_token_rate_limiter(max=60, window_ms=600_000))
  monkeypatch.setattr(order_signing_link_route, "poll_limiter", create_token_rate_limiter(max=900, window_ms=600_000))
  monkeypatch.setattr(trusted_origin, "resolve_request_app_origin", AsyncSpy(ORIGIN))
  return install(monkeypatch, order_signing, *SIGNING, answer=refused("INTERNAL_ERROR"))


class TestRefusesWhatIsNotALiveLink:
  async def test_answers_404_for_a_malformed_token_without_reading_the_database(self, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    resolve = AsyncSpy()
    monkeypatch.setattr(order_signing_link_route, "resolve_payment_signing_link", resolve)
    assert code(await world.client.get("/betala/short")) == (404, "NOT_FOUND")
    assert resolve.calls == []

  async def test_answers_404_for_an_unknown_token_looked_up_by_its_hash(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    token = await world.link()
    assert (await world.row())["token_hash"] == hashlib.sha256(token.encode()).hexdigest()
    assert (await world.start("p" * 43)).status_code == 404
    assert signing["start_payment_signing"].calls == []

  async def test_answers_404_for_an_expired_and_a_cancelled_link(self, world: World) -> None:
    past = datetime.now(UTC) - timedelta(seconds=1)
    token = await world.link(created_at=past - timedelta(hours=72), expires_at=past)
    assert (await world.client.get(f"/betala/{token}")).status_code == 404
    token = await world.link(cancelled_at=datetime.now(UTC))
    assert (await world.client.get(f"/betala/{token}")).status_code == 404

  async def test_answers_404_for_a_consumed_link_on_start_and_restart_but_keeps_the_basket_and_the_poll_open_for_an_hour(
    self, world: World, signing: dict[str, AsyncSpy]
  ) -> None:
    batch = await world.signing()
    signing["poll_payment_signing"].answer = view("signed", batch)
    token = await world.link(batch_id=batch, consumed_at=datetime.now(UTC) - timedelta(minutes=1))
    assert (await world.start(token)).status_code == 404
    assert (await world.restart(token, batch)).status_code == 404
    assert (await world.client.get(f"/betala/{token}")).status_code == 200
    assert (await world.poll(token, batch)).status_code == 200

    token = await world.link(batch_id=batch, consumed_at=datetime.now(UTC) - timedelta(hours=2))
    assert (await world.poll(token, batch)).status_code == 404

  async def test_answers_429_past_60_requests_per_token_in_ten_minutes_the_poll_has_its_own_budget(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch = await world.signing()
    signing["poll_payment_signing"].answer = view("awaiting_signature", batch)
    token = await world.link(batch_id=batch)
    for _ in range(60):
      assert (await world.client.get(f"/betala/{token}")).status_code == 200
    assert code(await world.client.get(f"/betala/{token}")) == (429, "RATE_LIMITED")
    assert (await world.poll(token, batch)).status_code == 200


class TestBasket:
  async def test_answers_the_basket_who_asked_each_payment_the_account_paying_the_total_and_the_state(self, world: World) -> None:
    token = await world.link()
    res = await world.client.get(f"/betala/{token}")
    assert res.status_code == 200
    data = res.json()["data"]
    expected = {
      "state": "ready",
      "company_name": "Bolaget AB",
      "requester": "Karin Byråsson",
      "note": "Oktober",
      "bank_name": "SEB",
      "account": {"name": "Företagskonto", "iban": "SE35 **** 0003"},
      "order_count": 2,
      "total_amount": 1475,
      "currency": "SEK",
      "signing": None,
      "second_signature_here": False,
    }
    assert {k: data[k] for k in expected} == expected
    assert data["orders"][0] == {
      "payment_order_id": world.orders[0],
      "payee_name": "Skatteverket",
      "payee_label": "BG 5050-1055",
      "amount": 737.5,
      "currency": "SEK",
      "requested_execution_date": "2026-10-20",
      "reference_type": "ocr",
      "reference": "1655446688087",
      "status": "approved",
    }
    assert len(data["orders"]) == 2
    assert token not in res.text


class TestStart:
  async def test_requires_the_typed_personnummer_and_a_known_method(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    token = await world.link()
    for missing in (None, "   "):
      assert code(await world.start(token, personal_number=missing)) == (400, "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED")
    assert (await world.start(token, method="sms")).status_code == 400
    assert signing["start_payment_signing"].calls == []

  async def test_signs_the_links_orders_as_the_sender_with_the_typed_number_and_comes_back_to_the_link(
    self, world: World, signing: dict[str, AsyncSpy]
  ) -> None:
    batch = await world.signing()
    signing["start_payment_signing"].answer = view("awaiting_signature", batch)
    token = await world.link()
    res = await world.start(token, method="redirect", personal_number=f" {PN} ", order_ids=[str(uuid4())])
    assert res.status_code == 200
    assert res.json()["data"]["batch_id"] == str(batch)
    op, input_ = signing["start_payment_signing"].last
    assert ctx_ids(op) == (world.company, world.user.id)
    assert input_ == {"orderIds": world.orders, "method": "redirect", "signer": SIGNER, "returnOrigin": ORIGIN, "returnPath": f"/betala/{token}"}
    # The link remembers its signing, so a reopened link resumes it.
    assert (await world.row())["batch_id"] == batch

  async def test_signs_nothing_when_an_order_left_approved_since_the_link_was_made(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    world.orders = [await world.order(20), await world.order(21, "cancelled")]
    assert code(await world.start(await world.link())) == (409, "PAYMENT_SIGNING_LINK_ORDERS_CHANGED")
    assert signing["start_payment_signing"].calls == []

  async def test_signs_a_link_for_the_second_signature_as_the_other_signatory_on_the_links_own_signing(
    self, world: World, signing: dict[str, AsyncSpy]
  ) -> None:
    batch = await world.signing("awaiting_second_signer")
    signing["start_second_signature"].answer = view("awaiting_signature", batch)
    world.orders = [await world.order(day, "awaiting_second_signer", signing=batch) for day in (20, 21)]
    token = await world.link(batch_id=batch)
    assert (await world.start(token)).status_code == 200
    assert signing["start_payment_signing"].calls == []
    op, input_ = signing["start_second_signature"].last
    assert ctx_ids(op) == (world.company, world.user.id)
    assert input_ == {"batchId": str(batch), "method": "qr", "signer": SIGNER, "returnOrigin": ORIGIN, "returnPath": f"/betala/{token}"}
    assert (await world.row())["batch_id"] == batch

  async def test_passes_a_refusal_of_the_signing_service_through_in_its_own_envelope(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    signing["start_payment_signing"].answer = refused("PAYMENT_COMPANY_VERIFICATION_REQUIRED")
    assert code(await world.start(await world.link())) == (409, "PAYMENT_COMPANY_VERIFICATION_REQUIRED")
    assert (await world.row())["batch_id"] is None


class TestPoll:
  async def test_answers_404_for_a_signing_that_is_not_the_links(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch, other = await world.signing(), await world.signing()
    world.orders = [await world.order(day, "awaiting_signature", signing=other) for day in (20, 21)]
    await world.order(22, "awaiting_signature", signing=other)
    token = await world.link(batch_id=batch)
    assert (await world.poll(token, other)).status_code == 404
    assert (await world.poll(token, "not-a-uuid")).status_code == 404
    assert signing["poll_payment_signing"].calls == []

  async def test_answers_a_signing_whose_payments_are_all_the_links(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    """signingBelongsToLink's second leg: a restart moved the payments, and recording the new id failed."""
    batch, moved = await world.signing(), await world.signing()
    world.orders = [await world.order(day, "awaiting_signature", signing=moved) for day in (20, 21)]
    signing["poll_payment_signing"].answer = view("awaiting_signature", moved)
    assert (await world.poll(await world.link(batch_id=batch), moved)).status_code == 200

  async def test_requires_the_typed_personnummer(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch = await world.signing()
    token = await world.link(batch_id=batch)
    assert code(await world.poll(token, batch, personal_number=None)) == (400, "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED")
    assert signing["poll_payment_signing"].calls == []

  async def test_polls_as_the_sender_with_the_typed_number_and_consumes_the_link_once_the_signing_finalised(
    self, world: World, signing: dict[str, AsyncSpy]
  ) -> None:
    batch = await world.signing()
    token = await world.link(batch_id=batch)
    signing["poll_payment_signing"].answer = view("awaiting_signature", batch)
    assert (await world.poll(token, batch)).status_code == 200
    op, input_ = signing["poll_payment_signing"].last
    assert ctx_ids(op) == (world.company, world.user.id)
    assert input_ == {"batchId": str(batch), "signer": SIGNER}
    assert (await world.row())["consumed_at"] is None

    signing["poll_payment_signing"].answer = view("signed", batch)
    assert (await world.poll(token, batch)).status_code == 200
    assert (await world.row())["consumed_at"] is not None

  async def test_also_consumes_it_when_the_bank_waits_for_a_second_signer(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch = await world.signing()
    signing["poll_payment_signing"].answer = view("awaiting_second_signer", batch)
    await world.poll(await world.link(batch_id=batch), batch)
    assert (await world.row())["consumed_at"] is not None

  async def test_keeps_the_link_open_when_the_second_signature_failed_for_another_try(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch = await world.signing()
    signing["poll_payment_signing"].answer = view("awaiting_second_signer", batch, failure_code="USER_CANCEL")
    assert (await world.poll(await world.link(batch_id=batch), batch)).status_code == 200
    assert (await world.row())["consumed_at"] is None


class TestRestart:
  async def test_signs_the_links_signing_again_with_the_typed_number_and_follows_it_to_a_new_batch(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch, new_batch = await world.signing(), await world.signing()
    signing["restart_payment_signing"].answer = view("awaiting_signature", new_batch)
    token = await world.link(batch_id=batch)
    assert (await world.restart(token, batch)).status_code == 200
    op, input_ = signing["restart_payment_signing"].last
    assert ctx_ids(op) == (world.company, world.user.id)
    assert input_ == {"batchId": str(batch), "method": "qr", "signer": SIGNER, "returnOrigin": ORIGIN, "returnPath": f"/betala/{token}"}
    assert (await world.row())["batch_id"] == new_batch

  async def test_requires_the_personnummer_and_the_links_own_signing(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    batch, other = await world.signing(), await world.signing()
    token = await world.link(batch_id=batch)
    assert code(await world.restart(token, batch, personal_number=None)) == (400, "PAYMENT_SIGNER_PERSONAL_NUMBER_REQUIRED")
    assert (await world.restart(token, other)).status_code == 404
    assert signing["restart_payment_signing"].calls == []


class TestNordeaCorporateNetbankLogonId:
  async def test_carries_the_typed_logon_id_on_the_start_the_restart_and_the_poll_and_no_key_without_one(
    self, world: World, signing: dict[str, AsyncSpy]
  ) -> None:
    batch = await world.signing()
    for spy in signing.values():
      spy.answer = view("awaiting_signature", batch)
    token = await world.link()
    await world.start(token, method="redirect", psu_authoriser_id=" corp-user-1 ")
    assert signing["start_payment_signing"].last[1]["signer"] == {**SIGNER, "psuAuthoriserId": "corp-user-1"}
    await world.restart(token, batch, psu_authoriser_id="corp-user-1")
    assert signing["restart_payment_signing"].last[1]["signer"]["psuAuthoriserId"] == "corp-user-1"
    await world.poll(token, batch, psu_authoriser_id="corp-user-1")
    assert signing["poll_payment_signing"].last[1]["signer"]["psuAuthoriserId"] == "corp-user-1"
    await world.poll(token, batch)
    assert "psuAuthoriserId" not in signing["poll_payment_signing"].last[1]["signer"]

  async def test_answers_400_for_a_logon_id_that_is_not_text(self, world: World, signing: dict[str, AsyncSpy]) -> None:
    assert (await world.start(await world.link(), psu_authoriser_id=42)).status_code == 400
    assert signing["start_payment_signing"].calls == []


class TestThePageOfTheLink:
  """The server half of src/app/betala/[token]/page.tsx, which no Accounted test covered."""

  @pytest.fixture(autouse=True)
  def door(self, monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
    door = AsyncSpy({"ok": True, "provider": object()})
    monkeypatch.setattr(order_switched_on, "open_payments_door", door)
    return door

  async def test_answers_the_basket_the_read_route_answers(self, world: World) -> None:
    token = await world.link()
    page = (await world.client.get(f"/betala/{token}/page")).json()["data"]
    assert page["status"] == "ok"
    assert page["link"]["company_name"] == "Bolaget AB"
    assert page["link"] == (await world.client.get(f"/betala/{token}")).json()["data"]

  async def test_says_when_the_company_may_not_pay_through_the_bank(self, world: World, door: AsyncSpy) -> None:
    door.answer = {"ok": False, "reason": "subscription"}
    res = await world.client.get(f"/betala/{await world.link()}/page")
    assert res.status_code == 200
    assert res.json() == {"data": {"status": "not_switched_on"}}

  async def test_a_link_its_signing_just_consumed_opens_whatever_the_door_says(self, world: World, door: AsyncSpy) -> None:
    door.answer = {"ok": False, "reason": "subscription"}
    token = await world.link(consumed_at=datetime.now(UTC) - timedelta(minutes=1))
    assert (await world.client.get(f"/betala/{token}/page")).json()["data"]["status"] == "ok"

  async def test_answers_404_for_an_unknown_and_a_long_consumed_link(self, world: World) -> None:
    assert (await world.client.get(f"/betala/{'y' * 43}/page")).status_code == 404
    token = await world.link(consumed_at=datetime.now(UTC) - timedelta(days=1))
    assert (await world.client.get(f"/betala/{token}/page")).status_code == 404
