"""Creating and leaving a company's Billo business mailbox (connectBilloReceive, billoRepresentativePreview and disconnectReceive of
src/lib/digital-mailboxes/connect.ts, which the TS tested only outside the rollout): the real client, rows and cipher."""

from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
import structlog
from api.auth.bankid import encrypt_personal_number, hash_personal_number
from api.models.user import User
from api.notifications.digital_mailboxes import connect, connections, providers
from api.notifications.digital_mailboxes.billo import create_billo_provider
from api.notifications.digital_mailboxes.http import DigitalMailboxApiError
from api.settings import settings
from api.tests.channels.billo_fake import HOSTS, ORG, PHONE, PNR, BilloFake, answer, body_of
from api.tests.invoicing.conftest import upsert_settings
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

LOG: Any = structlog.get_logger("test")
REPRESENTATIVE = {"email": "anna@example.test", "phone": PHONE}
ADDRESS = {"address_line1": " Testgatan 1 ", "postal_code": "111 22", "city": "Stockholm"}
WEBHOOK = "https://app.example/webhooks/billo"


@pytest.fixture
def billo(monkeypatch: pytest.MonkeyPatch) -> BilloFake:
  config = {"environment": "sandbox", "hosts": HOSTS, "partnerApiKey": "k", "sender": None, "webhookSecret": "whsec_x"}
  provider = create_billo_provider(config)
  monkeypatch.setattr(providers, "get_digital_mailbox_providers", lambda: {"billo": provider})
  monkeypatch.setattr(settings, "DIGITAL_MAILBOX_COMPANY_IDS", "*")
  monkeypatch.setattr(settings, "BILLO_WEBHOOK_URL", "")
  monkeypatch.setattr(connect, "_billo_webhook_registered", False)
  fake = BilloFake(monkeypatch)
  enrolment = {"enrollmentId": "en-1", "status": "Active", "customerNumber": "123", "billoAddress": {"line2": "BILLO"}}
  fake.responder = lambda url: answer(enrolment if url.endswith("/business") else {"id": "wh-1"})
  return fake


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  company_id = await make_company(session, user, active=False)
  await upsert_settings(session, company_id, user.id, company_name="Testbolaget AB", org_number=ORG, **ADDRESS)
  return company_id


@pytest_asyncio.fixture
async def bankid(session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "BANKID_ENCRYPTION_KEY", "a" * 64)
  await session.execute(
    text("""
      INSERT INTO bankid_identities (user_id, personal_number_hash, personal_number_enc, given_name, surname)
      VALUES (:u, :h, :enc, 'Anna', 'Testsson')
    """),
    {"u": user.id, "h": hash_personal_number(PNR), "enc": encrypt_personal_number(PNR)},
  )


async def connect_billo(session: AsyncSession, company_id: UUID, user: User) -> connect.ConnectOutcome:
  return await connect.connect_billo_receive(session, company_id=company_id, user_id=user.id, representative=REPRESENTATIVE, log=LOG)


async def test_the_preview_without_a_bankid_login_names_nobody(session: AsyncSession, user: User) -> None:
  assert await connect.billo_representative_preview(session, user.id) == {"name": None, "hasBankIdPersonnummer": False}


@pytest.mark.usefixtures("bankid", "billo")
async def test_the_preview_names_the_person_and_says_only_that_a_number_is_on_file(session: AsyncSession, user: User) -> None:
  assert await connect.billo_representative_preview(session, user.id) == {"name": "Anna Testsson", "hasBankIdPersonnummer": True}


@pytest.mark.usefixtures("bankid")
async def test_creates_the_mailbox_with_the_admin_as_representative_and_starts_reading_it(
  session: AsyncSession, company: UUID, user: User, billo: BilloFake, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(settings, "BILLO_WEBHOOK_URL", WEBHOOK)
  await connections.upsert_connection(session, company, "billo", {"provider_meta": {"kept": True}, "last_error": "x"})
  outcome = await connect_billo(session, company, user)
  assert outcome["ok"] is True
  enrol, register = billo.api_calls
  assert body_of(enrol)["customer"] == {
    "orgNumber": ORG,
    "companyName": "Testbolaget AB",
    "addressLine1": "Testgatan 1",
    "postalCode": "11122",
    "city": "Stockholm",
    "representativeName": "Anna Testsson",
    "representativeSsn": PNR,
    "representativeEmail": "anna@example.test",
    "representativePhone": PHONE,
  }
  assert body_of(register)["callbackUrl"] == WEBHOOK
  row = await connections.get_connection(session, company, "billo")
  assert outcome["data"] == row
  assert row is not None
  assert (row["receive_state"], row["account_ref"], row["mailbox_ref"], row["last_error"]) == ("active", "pc-fortknox", "en-1", None)
  assert row["receive_connected_by"] == str(user.id)
  assert row["receive_since"] == row["receive_connected_at"]
  consented_at = row["provider_meta"].pop("consented_at")
  assert consented_at
  assert row["provider_meta"] == {
    "kept": True,
    "enrolment_status": "Active",
    "customer_number": "123",
    "billo_address": {"line2": "BILLO"},
    "mandate": "not_required",
    "consented_by": str(user.id),
  }
  assert (await connect_billo(session, company, user))["code"] == "DIGITAL_MAILBOX_ALREADY_CONNECTED"


@pytest.mark.usefixtures("bankid")
async def test_a_webhook_that_cannot_be_registered_does_not_fail_the_connection_and_is_tried_again(
  session: AsyncSession, company: UUID, user: User, billo: BilloFake, monkeypatch: pytest.MonkeyPatch
) -> None:
  monkeypatch.setattr(settings, "BILLO_WEBHOOK_URL", WEBHOOK)
  billo.responder = lambda url: answer({}, 500) if url.endswith("/webhook") else answer({"enrollmentId": "en-1"})
  assert (await connect_billo(session, company, user))["ok"] is True
  # Tried again with the next mailbox, and once it is registered no more in this process.
  billo.responder = lambda url: answer({"enrollmentId": f"en-{len(billo.requests)}"})
  for _ in range(2):
    company_id = await make_company(session, user, active=False)
    await upsert_settings(session, company_id, user.id, company_name="Testbolaget AB", org_number=ORG, **ADDRESS)
    assert (await connect_billo(session, company_id, user))["ok"] is True
  assert [str(call.url).endswith("/webhook") for call in billo.api_calls] == [False, True, False, True, False]


async def test_refuses_an_admin_without_a_bankid_login(session: AsyncSession, company: UUID, user: User, billo: BilloFake) -> None:
  assert await connect_billo(session, company, user) == {"ok": False, "code": "DIGITAL_MAILBOX_BANKID_REQUIRED"}
  assert billo.requests == []


@pytest.mark.usefixtures("bankid")
@pytest.mark.parametrize("missing", ["address_line1", "postal_code", "city"])
async def test_refuses_a_company_without_its_address(session: AsyncSession, company: UUID, user: User, billo: BilloFake, missing: str) -> None:
  await upsert_settings(session, company, user.id, **{missing: " "})
  assert await connect_billo(session, company, user) == {"ok": False, "code": "DIGITAL_MAILBOX_ADDRESS_MISSING"}
  assert billo.requests == []


@pytest.mark.usefixtures("bankid")
@pytest.mark.parametrize(
  ("refusal", "code"),
  [
    ({"errorCode": 13, "title": "Taken"}, "DIGITAL_MAILBOX_ALREADY_ENROLLED_ELSEWHERE"),
    ({"errorCode": 7, "title": "Taken"}, "DIGITAL_MAILBOX_PROVIDER_FAILED"),
  ],
)
async def test_a_refused_enrolment_writes_nothing_and_says_whether_another_partner_holds_it(
  session: AsyncSession, company: UUID, user: User, billo: BilloFake, refusal: dict[str, Any], code: str
) -> None:
  def respond(url: str) -> httpx.Response:
    return answer(refusal, 409) if url.endswith("/business") else answer({"items": []})

  billo.responder = respond
  assert await connect_billo(session, company, user) == {"ok": False, "code": code, "reason": "enrol business mailbox answered 409: Taken"}
  assert await connections.get_connection(session, company, "billo") is None


async def test_stopping_ends_the_enrolment_at_billo_first_and_only_once(session: AsyncSession, company: UUID, billo: BilloFake) -> None:
  async def stop() -> connections.Connection | None:
    return await connect.disconnect_receive(session, company_id=company, provider="billo", log=LOG)

  assert await stop() is None
  active = {"receive_state": "active", "account_ref": "pc-fortknox", "mailbox_ref": "en-1"}
  await connections.upsert_connection(session, company, "billo", active)

  billo.responder = lambda url: answer({}, 500)
  with pytest.raises(DigitalMailboxApiError):
    await stop()
  row = await connections.get_connection(session, company, "billo")
  assert row is not None
  assert row["receive_state"] == "active"

  billo.responder = lambda url: answer({})
  ended = await stop()
  assert ended is not None
  assert (ended["receive_state"], ended["receive_ended_at"] is None) == ("ended", False)
  calls = len(billo.api_calls)
  assert await stop() == ended
  assert len(billo.api_calls) == calls


async def test_kivras_inbox_is_the_companys_own_to_switch_off_so_only_the_row_ends(session: AsyncSession, company: UUID, billo: BilloFake) -> None:
  await connections.upsert_connection(session, company, "kivra", {"receive_state": "active", "account_ref": "ck"})
  ended = await connect.disconnect_receive(session, company_id=company, provider="kivra", log=LOG)
  assert ended is not None
  assert ended["receive_state"] == "ended"
  assert billo.requests == []
