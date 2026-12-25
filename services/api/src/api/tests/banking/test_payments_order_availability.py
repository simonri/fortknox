"""Port of src/lib/payments/orders/__tests__/availability.test.ts (9): the company verification reads and starts. The stored record
answers when it is fresh, the provider is asked otherwise and every answer is written, a provider that does not answer leaves the last
record to speak, and a started form is remembered with its 24-hour link. (The readiness runs through its route in
test_payments_routes_libraries.py.)"""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.companies import capabilities
from api.invoices.service import OperationOutcome
from api.models.user import User
from api.settings import settings
from api.tests.banking.categorize_fakes import set_settings
from api.tests.banking.conftest import refuse
from api.tests.banking.ingest_world import IngestLog, failing_statement
from api.tests.banking.payment_provider_fake import Provider, provider_error
from api.transactions.bank_feed_invites import iso_ms
from api.transactions.operation_context import OperationContext
from api.transactions.payments import initiation_provider
from api.transactions.payments.order_availability import get_company_payment_verification, start_company_payment_verification
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 10, 13, 10, tzinfo=UTC)
HOUR = timedelta(hours=1)
VALID = {"status": "valid", "validUntil": "2027-10-03"}
FORM = "https://kyc.openbankingplatform.com/?instanceId=abc"


class World:
  def __init__(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    self.session, self.company, self.user, self.monkeypatch = session, company, user, monkeypatch
    self.log = IngestLog([])
    self.paid = True

  def bank(self, **answers: Any) -> Provider:
    provider = Provider(**answers)

    async def registered(_company_id: Any) -> Provider:
      return provider

    self.monkeypatch.setattr(initiation_provider, "get_payment_initiation_provider", registered)
    return provider

  def ctx(self, user_id: Any = None) -> OperationContext:
    return OperationContext(session=self.session, company_id=self.company, user_id=user_id or self.user.id, log=self.log)  # type: ignore[arg-type]

  async def read(self, **options: Any) -> OperationOutcome:
    return await get_company_payment_verification(self.ctx(), now=NOW, **options)

  async def start(self, user_id: Any = None, **options: Any) -> OperationOutcome:
    return await start_company_payment_verification(self.ctx(user_id), now=NOW, **options)

  async def store(self, **columns: Any) -> None:
    values = {"status": "valid", "valid_until": date(2027, 10, 3), "checked_at": NOW - HOUR, "link_created_at": None, "link_expires_at": None, **columns}
    await self.session.execute(text("DELETE FROM company_payment_verifications WHERE company_id = :c"), {"c": self.company})
    await self.session.execute(
      text(f"INSERT INTO company_payment_verifications (company_id, {', '.join(values)}) VALUES (:c, {', '.join(f':{k}' for k in values)})"),
      {"c": self.company, **values},
    )

  async def row(self) -> dict[str, Any] | None:
    row = (await self.session.execute(text("SELECT * FROM company_payment_verifications WHERE company_id = :c"), {"c": self.company})).mappings().one_or_none()
    return dict(row) if row else None

  async def org_number(self, value: str | None) -> None:
    await set_settings(self.session, self.company, org_number=value)
    await self.session.execute(text("UPDATE companies SET org_number = NULL WHERE id = :c"), {"c": self.company})


@pytest_asyncio.fixture
async def world(session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> World:
  world = World(session, company, user, monkeypatch)
  monkeypatch.setattr(settings, "OPENPAYMENTS_COMPANY_IDS", "")

  async def has_capability(*_: Any, **__: Any) -> bool:
    return world.paid

  monkeypatch.setattr(capabilities, "has_capability", has_capability)
  await world.org_number("5560160680")
  return world


def refusal(outcome: OperationOutcome) -> tuple[bool, str | None, Any]:
  return outcome.ok, outcome.code, outcome.details


class TestGetCompanyPaymentVerification:
  async def test_asks_the_provider_when_nothing_is_on_file_stores_the_answer_and_derives_the_state(self, world: World) -> None:
    bank = world.bank(get_company_verification=VALID)
    outcome = await world.read()
    assert (outcome.ok, outcome.data) == (
      True,
      {"status": "valid", "valid_until": "2027-10-03", "state": "valid", "link_expires_at": None, "checked_at": "2026-10-13T10:00:00.000Z"},
    )
    [(party,)] = bank.asked("get_company_verification")
    assert (party["companyId"], party["companyOrgNumber"], party["accountContext"]) == (world.company, "5560160680", "corporate")
    row = await world.row()
    assert row is not None
    assert (row["status"], row["valid_until"], row["checked_at"], row["link_created_at"]) == ("valid", date(2027, 10, 3), NOW, None)

  async def test_answers_the_stored_record_while_it_is_fresh_and_asks_again_when_forced_or_stale(self, world: World) -> None:
    bank = world.bank(get_company_verification=VALID)
    await world.store()
    fresh = await world.read()
    assert (fresh.data["state"], fresh.data["valid_until"]) == ("valid", "2027-10-03")
    assert bank.calls == []
    row = await world.row()
    assert row is not None
    assert row["checked_at"] == NOW - HOUR

    await world.read(refresh=True)
    assert len(bank.calls) == 1
    await world.store(checked_at=NOW - 7 * HOUR)
    await world.read()
    assert len(bank.calls) == 2

  async def test_asks_again_while_a_form_is_out_so_the_poll_sees_the_signature_land(self, world: World) -> None:
    bank = world.bank(get_company_verification=VALID)
    await world.store(status="invalid", valid_until=None, link_created_at=NOW - HOUR, link_expires_at=NOW + 23 * HOUR, checked_at=NOW - timedelta(minutes=1))
    outcome = await world.read()
    assert len(bank.calls) == 1
    assert (outcome.data["status"], outcome.data["state"]) == ("valid", "valid")
    assert datetime.fromisoformat(outcome.data["link_expires_at"]) == NOW + 23 * HOUR

  async def test_lets_the_last_known_record_speak_when_the_provider_does_not_answer_and_fails_only_with_nothing_on_file(self, world: World) -> None:
    world.bank(get_company_verification=provider_error("down", "TIMEOUT", True, 504))
    await world.store(checked_at=NOW - 8 * HOUR)
    known = await world.read()
    assert (known.ok, known.data["status"], known.data["state"], known.data["valid_until"]) == (True, "valid", "valid", "2027-10-03")
    [line] = world.log.lines
    assert (line["level"], line["code"], "stored record" in line["msg"]) == ("warn", "TIMEOUT", True)

    await world.session.execute(text("DELETE FROM company_payment_verifications"))
    assert refusal(await world.read()) == (False, "PAYMENT_PROVIDER_UNAVAILABLE", {"provider_code": "TIMEOUT"})
    # The provider's code rides along, so the refusal's log line names it.
    world.bank(get_company_verification=provider_error("no", "KYC_REFUSED", False, 400))
    assert refusal(await world.read()) == (False, "PAYMENT_PROVIDER_REFUSED", {"provider_code": "KYC_REFUSED"})

  async def test_refuses_behind_a_closed_door_and_without_an_organisationsnummer(self, world: World) -> None:
    initiation_provider.reset_payment_initiation_providers()
    assert refusal(await world.read()) == (False, "PAYMENTS_UNAVAILABLE", {"reason": "no_provider"})
    world.bank()
    world.paid = False
    assert refusal(await world.read()) == (False, "PAYMENTS_UNAVAILABLE", {"reason": "subscription"})
    world.paid = True
    await world.org_number(None)
    assert refusal(await world.read()) == (False, "PAYMENT_ORG_NUMBER_MISSING", {"field": "org_number", "reason": "missing"})

  async def test_addresses_an_enskild_firma_by_the_ten_digits_of_the_personnummer_stored_with_its_century(self, world: World) -> None:
    bank = world.bank(get_company_verification=VALID)
    await world.org_number("19121212-1212")
    assert (await world.read()).ok
    [(party,)] = bank.asked("get_company_verification")
    assert party["companyOrgNumber"] == "1212121212"

  async def test_a_record_that_cannot_be_read_never_stands_between_the_caller_and_the_answer(self, world: World) -> None:
    world.bank(get_company_verification=VALID)
    async with failing_statement(world.session, "FROM company_payment_verifications"):
      outcome = await world.read()
    assert (outcome.ok, outcome.data["state"]) == (True, "valid")
    assert world.log.lines[0]["error"] == "boom"


class TestStartCompanyPaymentVerification:
  async def test_a_link_that_cannot_be_stored_is_still_handed_to_the_person_and_its_url_never_logged(self, world: World) -> None:
    world.bank(start_company_verification={"url": FORM})
    async with refuse(world.session, "company_payment_verifications", "INSERT", "no store"):
      outcome = await world.start()
    assert (outcome.data["url"], outcome.data["state"]) == (FORM, "form_open")
    assert [(line["level"], line["error"]) for line in world.log.lines] == [("warn", "no store")]

  async def test_creates_the_form_remembers_the_link_for_24_hours_and_answers_form_open(self, world: World) -> None:
    world.bank(start_company_verification={"url": FORM})
    outcome = await world.start()
    assert (outcome.ok, outcome.data) == (True, {"url": FORM, "expires_at": iso_ms(NOW + 24 * HOUR), "state": "form_open"})
    row = await world.row()
    assert row is not None
    columns = ("link_url", "link_created_at", "link_expires_at", "handed_off_at", "started_by")
    assert [row[c] for c in columns] == [FORM, NOW, NOW + 24 * HOUR, None, world.user.id]

  async def test_marks_the_hand_off_when_the_link_is_for_a_firmatecknare_and_stores_no_non_person_actor(self, world: World) -> None:
    world.bank(start_company_verification={"url": "https://kyc.example/?i=1"})
    outcome = await world.start("anonymous", handoff=True)
    assert (outcome.ok, outcome.data["state"]) == (True, "awaiting_signatory")
    row = await world.row()
    assert row is not None
    assert (row["handed_off_at"], row["started_by"]) == (NOW, None)

  async def test_writes_nothing_when_the_provider_refuses_to_create_the_form(self, world: World) -> None:
    world.bank(start_company_verification=provider_error("no", "KYC_REFUSED", False, 400))
    assert refusal(await world.start()) == (False, "PAYMENT_PROVIDER_REFUSED", {"provider_code": "KYC_REFUSED"})
    assert await world.row() is None
