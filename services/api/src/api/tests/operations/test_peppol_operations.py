"""The Peppol operations run their services (src/lib/operations/peppol.ts). Accounted tests them through its doors, whose test files come with
the v1 routes and the MCP tools (public_api, mcp); what each operation says of itself and accepts is pinned to Accounted in
tests/parity/agent/test_parity_agent_api09_part1.py."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.invoices import peppol_registration, peppol_transport
from api.invoices import service as invoices_service
from api.models.user import User
from api.onboarding import service as onboarding_service
from api.operations.peppol import (
  INVOICES_PEPPOL_DELIVERIES,
  INVOICES_PEPPOL_READINESS,
  INVOICES_SEND_PEPPOL,
  PEPPOL_GET_REGISTRATION,
  PEPPOL_REGISTER,
  PEPPOL_REQUEST_ACCESS,
)
from api.peppol import service as peppol_service
from api.settings import settings
from api.tests.invoicing.conftest import insert_invoice, make_company, set_role, upsert_settings
from api.tests.invoicing.owner_fakes import PEPPOL_FAKES, is_sandbox_company
from api.tests.invoicing.peppol_rows import insert_delivery, insert_registration
from api.tests.invoicing.test_peppol_send_route import INVOICE_ID, FakeTransport, Lifecycle, grant_access, ready
from api.tests.ledger.owner_fakes import fake_if_stubbed
from api.tests.operations.door import Door
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

INVOICE = {"invoice_id": str(INVOICE_ID)}


class AccessPoint(FakeTransport):
  async def register_recipient(self, request: Any) -> Any:
    raise AssertionError("the registration itself is stood in for")


@pytest_asyncio.fixture
async def company(session: AsyncSession, user: User) -> UUID:
  return await make_company(session, user)


@pytest.fixture
def door(session: AsyncSession, company: UUID, user: User) -> Door:
  return Door(session, company, user.id)


@pytest.fixture(autouse=True)
def transport(monkeypatch: pytest.MonkeyPatch) -> AccessPoint:
  access_point = AccessPoint()
  fake_if_stubbed(monkeypatch, onboarding_service, "is_sandbox_company", is_sandbox_company)
  fakes = {**PEPPOL_FAKES, "record_peppol_delivery_event": Lifecycle()}
  for name, fake in fakes.items():
    fake_if_stubbed(monkeypatch, peppol_service, name, fake)
  monkeypatch.setattr(peppol_transport, "_transports", {})
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "qvalia")
  peppol_transport.register_peppol_transport(access_point)
  monkeypatch.setattr(invoices_service, "resolve_peppol_transport", lambda: access_point)
  return access_point


async def _company_settings(door: Door, **values: Any) -> None:
  named = {"company_name": "Arcim Technology AB", "org_number": "559538-6219", "city": "Stockholm", "country": "SE", "entity_type": "aktiebolag"}
  await upsert_settings(door.session, door.company_id, door.user_id, **{**named, **values})


class TestAnInvoice:
  async def test_says_whether_it_can_go_and_to_whom(self, door: Door, user: User) -> None:
    await ready(door.session, door.company_id, user)
    data = (await door.call(INVOICES_PEPPOL_READINESS, INVOICE)).data
    assert (data["ready"], data["blockers"], data["recipient"]) == (True, [], {"scheme": "0007", "identifier": "5566778899"})
    assert (await door.call(INVOICES_PEPPOL_READINESS, {"invoice_id": str(uuid4())})).code == "INVOICE_NOT_FOUND"

  async def test_is_sent_once_and_its_delivery_is_listed(self, door: Door, user: User, transport: AccessPoint, monkeypatch: pytest.MonkeyPatch) -> None:
    await ready(door.session, door.company_id, user)
    assert (await door.call(INVOICES_SEND_PEPPOL, INVOICE, dry_run=True)).preview["transport_provider"] == "qvalia"
    assert transport.submissions == []

    sent = (await door.call(INVOICES_SEND_PEPPOL, INVOICE)).data
    assert (sent["network_submitted"], sent["already_submitted"], sent["issuance"]) == (True, False, None)
    assert (sent["delivery"]["status"], sent["delivery"]["provider_submission_id"]) == ("submission_accepted", "int-1")

    listed = (await door.call(INVOICES_PEPPOL_DELIVERIES, INVOICE)).data
    assert listed["invoice_id"] == str(INVOICE_ID)
    assert [delivery["delivery_id"] for delivery in listed["deliveries"]] == [sent["delivery"]["delivery_id"]]
    assert listed["transport"] == {"available": True, "provider": "qvalia", "reason": None}
    assert (listed["access"]["status"], listed["access"]["receive_enabled"], listed["access"]["max_sends"]) == ("enabled", False, 50)

    async def live(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
      return {"id": sent["delivery"]["delivery_id"], **sent["delivery"]}

    monkeypatch.setattr(peppol_service, "stage_peppol_delivery_as_actor", live)
    again = (await door.call(INVOICES_SEND_PEPPOL, INVOICE)).data
    assert (again["already_submitted"], again["delivery"], len(transport.submissions)) == (True, sent["delivery"], 1)

  async def test_a_delivery_without_an_outcome_for_a_day_says_so(self, door: Door, user: User, transport: AccessPoint, monkeypatch: pytest.MonkeyPatch) -> None:
    invoice_id = await insert_invoice(door.session, door.company_id, user.id, status="sent", invoice_number="F-1")
    for hours, number in ((25, "one"), (23, "two")):
      when = datetime.now(UTC) - timedelta(hours=hours)
      columns = {"invoice_id": invoice_id, "status_at": when, "created_at": when, "xml_payload": f"<Invoice>{number}</Invoice>"}
      await insert_delivery(door.session, door.company_id, user.id, **columns)
    monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")
    listed = (await door.call(INVOICES_PEPPOL_DELIVERIES, {"invoice_id": str(invoice_id)})).data
    assert [delivery.get("outcome_unreported") for delivery in listed["deliveries"]] == [None, True]
    assert "do not resend" in listed["deliveries"][1]["outcome_hint"]
    assert listed["transport"] == {"available": False, "provider": None, "reason": "provider_selection_required"}


class TestReceiving:
  async def test_reads_the_registration_and_whether_trying_again_can_help(self, door: Door, user: User) -> None:
    await _company_settings(door)
    await grant_access(door.session, door.company_id, user)
    data = (await door.call(PEPPOL_GET_REGISTRATION, {})).data
    assert (data["registration"], data["participant"], data["receiving_supported"]) == (None, {"ok": True, "code": None}, True)
    row = await insert_registration(
      door.session, door.company_id, user.id, status="failed", last_error="secret prose", last_error_code="CONNECTOR_PEPPOL_PARTICIPANT_TAKEN"
    )
    registration = (await door.call(PEPPOL_GET_REGISTRATION, {})).data["registration"]
    assert (registration["registration_id"], registration["status"]) == (str(row["id"]), "failed")
    assert (registration["stale_pending"], registration["can_retry"]) == (False, False)
    assert "secret prose" not in str(registration)

  async def test_registers_for_an_owner_only(self, door: Door, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    await _company_settings(door)
    await grant_access(door.session, door.company_id, user)
    dry = await door.call(PEPPOL_REGISTER, {}, dry_run=True)
    assert (dry.ok, dry.preview["participant_id"], dry.preview["action"]) == (True, "0007:5595386219", "register")

    async def published(session: AsyncSession, company_id: UUID, user_id: UUID, *_rest: Any) -> Any:
      await insert_registration(session, company_id, user_id)
      row = await peppol_registration.get_peppol_registration(session, company_id, "qvalia")
      return peppol_registration.PeppolRegistrationResult(ok=True, registration=row)

    monkeypatch.setattr(peppol_registration, "register_company_for_peppol_receiving", published)
    outcome = await door.call(PEPPOL_REGISTER, {})
    assert (outcome.created, outcome.data["registration"]["status"]) == (True, "registered")

    await set_role(door.session, door.company_id, door.user_id, "member")
    assert (await door.call(PEPPOL_REGISTER, {}, dry_run=True)).code == "FORBIDDEN"


class TestRequestingAccess:
  async def test_switches_peppol_on(self, door: Door, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "EVERYTHING_FREE", True)
    await _company_settings(door)
    body = {"wants_receiving": True, "note": " Vi fakturerar kommuner. "}
    assert (await door.call(PEPPOL_REQUEST_ACCESS, body, dry_run=True)).preview["note"] == "Vi fakturerar kommuner."
    outcome = await door.call(PEPPOL_REQUEST_ACCESS, body)
    assert (outcome.created, outcome.data["created"], outcome.data["plan_required"]) == (True, True, False)
    access = outcome.data["access"]
    assert (access["status"], access["send_enabled"], access["receive_enabled"]) == ("enabled", True, True)
    assert (await door.session.execute(text("SELECT count(*) FROM peppol_access WHERE company_id = :c"), {"c": door.company_id})).scalar_one() == 1
    assert (await door.call(PEPPOL_REQUEST_ACCESS, {})).code == "PEPPOL_ACCESS_ALREADY_ENABLED"

  async def test_choosing_receiving_is_for_owners_and_admins(self, door: Door) -> None:
    await _company_settings(door)
    await set_role(door.session, door.company_id, door.user_id, "member")
    assert (await door.call(PEPPOL_REQUEST_ACCESS, {"wants_receiving": True}, dry_run=True)).code == "FORBIDDEN"
    assert (await door.call(PEPPOL_REQUEST_ACCESS, {}, dry_run=True)).ok
