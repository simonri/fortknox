"""Port of src/app/api/bank/open-payments/__tests__/invites.test.ts (8): POST /bank/open-payments/invites, the signatory
link. The door is a stub, faked as the TS mocked it; the row, the admin check and the mail body are the real ones."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.mailer import brand_sender, send_bank_connect_invite
from api.models.user import User
from api.tests.banking.bank_feed_fakes import AsyncSpy
from api.tests.banking.conftest import insert_bank_connection, set_role
from api.tests.ledger.conftest import anonymous
from api.tests.tenancy.conftest import make_company
from api.transactions import bank_feed_door
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

URL = "/bank/open-payments/invites"


class Mail:
  def __init__(self) -> None:
    self.sent: list[Any] = []
    self.success = True

  def is_configured(self) -> bool:
    return True

  async def send_email(self, options: Any) -> Any:
    self.sent.append(options)
    return type("Result", (), {"success": self.success, "message_id": "m-1", "error": None if self.success else "provider down"})()


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mail:
  service = Mail()
  monkeypatch.setattr(send_bank_connect_invite, "get_email_service", lambda: service)
  monkeypatch.setattr(brand_sender, "get_base_url_for_company", AsyncSpy("https://app.accounted.se"))
  return service


@pytest.fixture(autouse=True)
def door(monkeypatch: pytest.MonkeyPatch) -> AsyncSpy:
  spy = AsyncSpy({"ok": True, "connect": {}})
  monkeypatch.setattr(bank_feed_door, "open_bank_feed_door", spy)
  return spy


async def invites(session: AsyncSession) -> list[dict[str, Any]]:
  return [dict(r) for r in (await session.execute(text("SELECT * FROM bank_connect_invites"))).mappings()]


async def test_answers_401_without_a_session(app: FastAPI, session: AsyncSession, company: UUID) -> None:
  assert (await anonymous(app, "POST", URL, json={"offer_payments": True})).status_code == 401
  assert await invites(session) == []


async def test_answers_403_for_a_member_who_is_neither_owner_nor_admin(client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User) -> None:
  await set_role(session, company, user.id, "member")
  res = await client.post(URL, json={"offer_payments": True})
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "FORBIDDEN"
  assert await invites(session) == []


async def test_answers_403_when_the_company_is_not_switched_on_before_anything_is_stored(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, door: AsyncSpy
) -> None:
  door.answer = {"ok": False, "reason": "not_in_pilot"}
  res = await client.post(URL, json={"offer_payments": True})
  assert res.status_code == 403
  assert res.json()["error"]["code"] == "OPEN_BANKING_NOT_AVAILABLE"
  assert await invites(session) == []


async def test_answers_400_for_a_malformed_body(client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
  for body in ({"offer_payments": "yes"}, {"bic": "swedbank"}, {"recipient_email": "not-an-address"}, {"replace_connection_id": "nope"}):
    assert (await client.post(URL, json=body)).status_code == 400
  assert await invites(session) == []


async def test_creates_the_link_and_answers_its_url_without_mailing_when_no_recipient_is_given(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mail: Mail
) -> None:
  res = await client.post(URL, json={"offer_payments": True, "bic": "SWEDSESS"})
  assert res.status_code == 200
  data = res.json()["data"]
  base, token = data["url"].split("/koppla/")
  assert base == "https://app.accounted.se"
  assert len(token) == 43
  assert data["email_sent"] is False
  assert datetime.fromisoformat(data["expires_at"]) - datetime.now(UTC) > timedelta(days=6.9)
  [row] = await invites(session)
  assert str(row["id"]) == data["invite_id"]
  assert (row["company_id"], row["created_by"], row["bic"], row["offer_payments"], row["recipient_email"]) == (company, user.id, "SWEDSESS", True, None)
  assert len(row["token_hash"]) == 64
  # The clear token is in the URL and nowhere in the row.
  assert token not in str(row)
  assert mail.sent == []


async def test_mails_the_link_to_the_recipient_logs_the_send_on_the_row_and_still_answers_the_url(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mail: Mail
) -> None:
  await session.execute(text("UPDATE companies SET name = 'Bolaget AB' WHERE id = :c"), {"c": company})
  replaced = await insert_bank_connection(session, company, user.id, bank_name="Swedbank")
  body = {"offer_payments": True, "recipient_email": "Anna@Example.se", "replace_connection_id": str(replaced), "bank_name": "Swedbank"}
  res = await client.post(URL, json=body)
  assert res.status_code == 200
  data = res.json()["data"]
  assert data["email_sent"] is True
  [sent] = mail.sent
  assert sent.to == "Anna@Example.se"
  assert sent.subject == "Koppla banken för Bolaget AB med BankID"
  assert data["url"] in sent.text
  assert "hos Swedbank" in sent.text
  assert "giltig i 7 dagar" in sent.text
  assert "Bolaget AB" in sent.html
  [row] = await invites(session)
  assert (row["recipient_email"], row["replace_connection_id"]) == ("anna@example.se", replaced)
  assert row["mail_sent_at"] is not None


async def test_answers_email_sent_false_link_intact_when_the_mail_service_refuses(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, mail: Mail
) -> None:
  mail.success = False
  res = await client.post(URL, json={"offer_payments": False, "recipient_email": "anna@example.se"})
  assert res.status_code == 200
  assert res.json()["data"]["email_sent"] is False
  assert "/koppla/" in res.json()["data"]["url"]
  [row] = await invites(session)
  assert row["mail_sent_at"] is None


async def test_answers_404_when_the_connection_to_replace_is_not_the_companys_or_has_ended(
  client: httpx.AsyncClient, session: AsyncSession, company: UUID, user: User, mail: Mail
) -> None:
  elsewhere = await insert_bank_connection(session, await make_company(session, user, name="Annat AB", active=False), user.id)
  ended = await insert_bank_connection(session, company, user.id, status="revoked")
  for connection_id in (elsewhere, ended):
    res = await client.post(URL, json={"offer_payments": True, "replace_connection_id": str(connection_id)})
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "NOT_FOUND"
  assert await invites(session) == []
