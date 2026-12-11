"""Ports of src/app/api/settings/peppol/__tests__/route.test.ts (16) and
src/app/api/settings/peppol/access/__tests__/route.test.ts (12), at the f55bc8614 pin (tenancy.delta.02): the access
request applies the plan rule at once instead of mailing the operators, and a send-only company chooses receiving
itself. Those rules are lib/invoices/peppol-settings-service.ts at the pin (invoicing.delta.16).

Accounted's cases drive invoicing's Peppol services (lib/invoices/peppol-settings-service.ts, peppol-registration.ts,
peppol-transport.ts) through these routes, with a registered fake transport. Those services are invoicing's stubs
until invoicing.api.09/.10 land, so every case whose assertion rests on their behavior is needs_stub; it seeds the
rows Accounted queued and drives the route with a fake transport where the TS registered one. The 401s and the
route's own mapping (registration_payload, the verdict envelope) run now, over faked service outcomes.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from api.common.route_context import request_user
from api.companies import peppol_endpoints
from api.invoices import service as invoices
from api.models.user import User
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

PEPPOL_SERVICES = "api.invoices.service.get_peppol_registration_status"
PEPPOL_REGISTER = "api.invoices.service.register_peppol_participant"
PEPPOL_DEREGISTER = "api.invoices.service.deregister_company_from_peppol_receiving"
PEPPOL_ACCESS = "api.invoices.service.request_peppol_access_for_company"


async def anonymous(app: FastAPI, method: str, url: str, **kwargs: Any) -> httpx.Response:
  override = app.dependency_overrides.pop(request_user)
  try:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as anon:
      return await anon.request(method, url, **kwargs)
  finally:
    app.dependency_overrides[request_user] = override


REGISTERED_ROW: dict[str, Any] = {
  "id": "reg-1",
  "company_id": "company-1",
  "user_id": "user-1",
  "provider": "qvalia",
  "provider_account_reference": "SE5595386219",
  "participant_scheme": "0007",
  "participant_identifier": "5595386219",
  "status": "registered",
  "business_card": {},
  "document_types": [],
  "registered_at": "2026-08-21T16:00:00.000Z",
  "deregistered_at": None,
  "last_error": None,
  "last_error_code": None,
  "created_at": "2026-08-21T15:59:00.000Z",
  "updated_at": "2026-08-21T16:00:00.000Z",
}

COMPANY_SETTINGS = {"org_number": "559538-6219", "company_name": "Arcim Technology AB", "vat_number": "SE559538621901", "city": "Stockholm", "country": "SE"}
PERSONNUMMER_SETTINGS = {"org_number": "800101-1234", "company_name": "Firma", "vat_number": None, "city": None, "country": "SE"}


@dataclass
class FakeTransport:
  """lib/invoices/peppol-transport.ts PeppolTransport, as the TS cases built it with makeTransport()."""

  provider: str = "qvalia"
  tenant_id: str = "SE5595386219"
  register_error: Exception | None = None
  unregister_error: Exception | None = None
  registered: list[Any] = field(default_factory=list)
  unregistered: list[dict[str, str]] = field(default_factory=list)

  async def register_recipient(self, request: Any) -> dict[str, Any]:
    self.registered.append(request)
    if self.register_error is not None:
      raise self.register_error
    return {"status": "registered", "participant": {"scheme": "0007", "identifier": "5595386219"}, "providerAccountReference": "SE5595386219", "raw": {}}

  async def unregister_recipient(self, participant: dict[str, str]) -> None:
    self.unregistered.append(participant)
    if self.unregister_error is not None:
      raise self.unregister_error


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> FakeTransport:
  fake = FakeTransport()
  monkeypatch.setattr(invoices, "resolve_peppol_transport", lambda: fake)
  return fake


async def seed_settings(session: AsyncSession, company_id: UUID, user: User, values: dict[str, Any]) -> None:
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, user_id, org_number, company_name, vat_number, city, country)
      VALUES (:c, :u, :org_number, :company_name, :vat_number, :city, :country)
    """),
    {"c": company_id, "u": user.id, **values},
  )


async def seed_access(session: AsyncSession, company_id: UUID, **values: Any) -> None:
  row = {"status": "enabled", "max_sends": 50, "receive_enabled": True, **values}
  await session.execute(
    text("INSERT INTO peppol_access (company_id, status, max_sends, receive_enabled, enabled_at) VALUES (:c, :status, :max_sends, :receive_enabled, now())"),
    {"c": company_id, **row},
  )


async def seed_registration(session: AsyncSession, company_id: UUID, user: User, **values: Any) -> None:
  row = {
    "status": "registered",
    "last_error_code": None,
    "last_error": None,
    "registered_at": datetime(2026, 8, 21, 16, tzinfo=UTC),
    "updated_at": datetime(2026, 8, 21, 16, tzinfo=UTC),
    **values,
  }
  await session.execute(
    text("""
      INSERT INTO peppol_registrations (company_id, user_id, provider, provider_account_reference, participant_scheme, participant_identifier,
                                        status, registered_at, last_error, last_error_code, updated_at)
      VALUES (:c, :u, 'qvalia', 'SE5595386219', '0007', '5595386219', :status, :registered_at, :last_error, :last_error_code, :updated_at)
    """),
    {"c": company_id, "u": user.id, **row},
  )


# ── The route's own mapping, over faked service outcomes ─────────────────────────────────────────────────────


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
  """is_stale_peppol_pending / can_retry_peppol_registration (invoicing's stubs) as the registry decides them for
  the rows these cases send: never stale, retry only a failed row without a permanent code."""
  monkeypatch.setattr(invoices, "is_stale_peppol_pending", lambda row: False)
  monkeypatch.setattr(invoices, "can_retry_peppol_registration", lambda row: row["status"] == "failed")


class TestPeppolSettings:
  async def test_gives_the_connector_call_room_to_finish(self) -> None:
    # Accounted's route exported maxDuration >= 90 so the 50 s transport call could finish. Fortknox's API has no
    # platform timeout: the request runs as long as the transport takes, so no route-level budget can cut it off.
    assert not hasattr(peppol_endpoints, "maxDuration")

  async def test_get_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "GET", "/settings/peppol")).status_code == 401

  @pytest.mark.needs_stub(PEPPOL_SERVICES)
  async def test_get_tells_the_truth_when_no_access_point_is_switched_on(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(invoices, "resolve_peppol_transport", lambda: None)
    response = await client.get("/settings/peppol")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["transport"]["available"] is False
    assert data["receiving_supported"] is False
    assert data["access"]["status"] == "none"
    assert data["access"]["send_enabled"] is False
    assert data["participant"] == {"ok": False, "code": "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED"}
    assert data["registration"] is None

  async def test_get_returns_the_live_registration_and_the_stable_error_code_never_the_raw_text(
    self, client: httpx.AsyncClient, company: UUID, registry: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def status(ctx: invoices.PeppolOperationContext) -> invoices.OperationOutcome:
      return invoices.OperationOutcome(
        ok=True,
        data={
          "transport": {"available": True},
          "receiving_supported": True,
          "participant": {"ok": True, "code": None},
          "access": {"status": "enabled", "send_enabled": True, "receive_enabled": True, "sent_count": 3, "remaining_sends": 47},
          "registration": {**REGISTERED_ROW, "last_error": "Connector: Qvalia answered 500: Something went wrong"},
        },
      )

    monkeypatch.setattr(invoices, "get_peppol_registration_status", status)
    response = await client.get("/settings/peppol")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "private, no-store"
    data = response.json()["data"]
    assert data["receiving_supported"] is True
    assert data["participant"] == {"ok": True, "code": None}
    assert data["access"]["remaining_sends"] == 47
    assert data["registration"] == {
      "id": "reg-1",
      "provider": "qvalia",
      "participant_scheme": "0007",
      "participant_identifier": "5595386219",
      "status": "registered",
      "registered_at": "2026-08-21T16:00:00.000Z",
      "deregistered_at": None,
      "last_error_code": None,
      "stale_pending": False,
      "can_retry": False,
      "updated_at": "2026-08-21T16:00:00.000Z",
    }
    assert "business_card" not in data["registration"]
    assert "Something went wrong" not in response.text

  @pytest.mark.needs_stub(PEPPOL_SERVICES)
  async def test_get_reports_a_personnummer_company_as_ineligible_and_surfaces_the_failed_row_code(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport
  ) -> None:
    await seed_registration(
      session,
      company,
      user,
      status="failed",
      registered_at=None,
      last_error="Connector: Qvalia answered 500: Something went wrong with the request",
      last_error_code="CONNECTOR_UPSTREAM_ERROR",
    )
    await seed_settings(session, company, user, PERSONNUMMER_SETTINGS)
    await seed_access(session, company)
    response = await client.get("/settings/peppol")
    data = response.json()["data"]
    assert data["participant"] == {"ok": False, "code": "PEPPOL_REGISTRATION_PERSONAL_NUMBER"}
    assert (data["registration"]["status"], data["registration"]["last_error_code"], data["registration"]["can_retry"]) == (
      "failed",
      "CONNECTOR_UPSTREAM_ERROR",
      True,
    )
    assert "Something went wrong" not in response.text

  @pytest.mark.needs_stub("api.invoices.service.can_retry_peppol_registration")
  @pytest.mark.parametrize(
    ("status", "code", "expected"),
    [
      ("failed", "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN", False),
      ("failed", "PEPPOL_REGISTRATION_REJECTED", False),
      ("failed", "PEPPOL_REGISTRATION_FAILED", True),
      ("failed", None, True),
      ("registered", "CONNECTOR_RATE_LIMITED", True),
      ("registered", "CONNECTOR_PEPPOL_PARTICIPANT_NOT_ALLOWED", False),
    ],
  )
  async def test_get_decides_can_retry_server_side(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport, status: str, code: str | None, expected: bool
  ) -> None:
    await seed_registration(
      session, company, user, status=status, registered_at=datetime(2026, 8, 21, 16, tzinfo=UTC) if status == "registered" else None, last_error_code=code
    )
    await seed_settings(session, company, user, COMPANY_SETTINGS)
    await seed_access(session, company)
    registration = (await client.get("/settings/peppol")).json()["data"]["registration"]
    assert (registration["status"], registration["last_error_code"], registration["can_retry"]) == (status, code, expected)

  @pytest.mark.needs_stub(PEPPOL_SERVICES)
  async def test_get_answers_the_standard_error_envelope_when_the_settings_read_fails(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport
  ) -> None:
    await seed_registration(session, company, user)
    await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_gone"))
    response = await client.get("/settings/peppol")
    # A statement timeout is transient: 503 TRANSIENT_ERROR, still never a success; a missing table is a 500.
    assert response.status_code in (500, 503)
    body = response.json()
    assert body["error"]["code"]
    assert "data" not in body
    assert "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED" not in response.text

  @pytest.mark.needs_stub("api.invoices.service.is_stale_peppol_pending")
  async def test_get_marks_a_pending_row_older_than_five_minutes_as_stale(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport
  ) -> None:
    await seed_registration(session, company, user, status="pending", registered_at=None, updated_at=datetime.now(UTC) - timedelta(minutes=6))
    await seed_settings(session, company, user, COMPANY_SETTINGS)
    await seed_access(session, company)
    registration = (await client.get("/settings/peppol")).json()["data"]["registration"]
    assert (registration["status"], registration["stale_pending"], registration["can_retry"]) == ("pending", True, True)

  @pytest.mark.needs_stub(PEPPOL_REGISTER)
  async def test_post_refuses_without_a_transport_and_in_the_sandbox(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(invoices, "resolve_peppol_transport", lambda: None)
    assert (await client.post("/settings/peppol")).status_code == 503
    fake = FakeTransport()
    monkeypatch.setattr(invoices, "resolve_peppol_transport", lambda: fake)
    await session.execute(text("UPDATE companies SET is_sandbox = true WHERE id = :c"), {"c": company})
    response = await client.post("/settings/peppol")
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PEPPOL_SANDBOX_NOT_ALLOWED"

  @pytest.mark.needs_stub(PEPPOL_REGISTER)
  async def test_post_refuses_receiving_without_peppol_access(self, client: httpx.AsyncClient, company: UUID, transport: FakeTransport) -> None:
    locked = await client.post("/settings/peppol")
    assert locked.status_code == 403
    assert locked.json()["error"]["code"] == "PEPPOL_ACCESS_REQUIRED"
    assert transport.registered == []

  @pytest.mark.needs_stub(PEPPOL_REGISTER)
  async def test_post_lets_a_send_only_company_choose_receiving_itself_records_the_choice_then_publishes(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport
  ) -> None:
    await seed_settings(session, company, user, COMPANY_SETTINGS)
    await seed_access(session, company, receive_enabled=False)
    response = await client.post("/settings/peppol")
    assert response.status_code == 201
    assert len(transport.registered) == 1
    receive_enabled = (await session.execute(text("SELECT receive_enabled FROM peppol_access WHERE company_id = :c"), {"c": company})).scalar_one()
    assert receive_enabled is True

  async def test_post_registers_the_company_and_returns_the_minimized_registration(
    self, client: httpx.AsyncClient, company: UUID, registry: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def register(ctx: invoices.PeppolOperationContext) -> invoices.OperationOutcome:
      return invoices.OperationOutcome(ok=True, data={"registration": REGISTERED_ROW})

    monkeypatch.setattr(invoices, "register_peppol_participant", register)
    response = await client.post("/settings/peppol")
    assert response.status_code == 201
    registration = response.json()["data"]["registration"]
    assert (registration["status"], registration["participant_scheme"], registration["last_error_code"]) == ("registered", "0007", None)

  @pytest.mark.needs_stub(PEPPOL_REGISTER)
  async def test_post_maps_a_personnummer_based_company_to_a_422_with_the_reason(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport
  ) -> None:
    await seed_access(session, company)
    await seed_settings(session, company, user, PERSONNUMMER_SETTINGS)
    response = await client.post("/settings/peppol")
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PEPPOL_REGISTRATION_PERSONAL_NUMBER"

  async def test_post_maps_a_permanent_hosted_refusal_to_peppol_registration_rejected(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def register(ctx: invoices.PeppolOperationContext) -> invoices.OperationOutcome:
      return invoices.OperationOutcome(
        ok=False, code="PEPPOL_REGISTRATION_REJECTED", details={"reason": "registered by another key", "code": "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN"}
      )

    monkeypatch.setattr(invoices, "register_peppol_participant", register)
    response = await client.post("/settings/peppol")
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_REGISTRATION_REJECTED"
    assert error["details"] == {"reason": "registered by another key", "code": "CONNECTOR_PEPPOL_PARTICIPANT_TAKEN"}
    assert "avvisades" in error["message"]

  async def test_post_maps_a_transient_hosted_failure_to_peppol_registration_failed(
    self, client: httpx.AsyncClient, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    async def register(ctx: invoices.PeppolOperationContext) -> invoices.OperationOutcome:
      return invoices.OperationOutcome(
        ok=False, code="PEPPOL_REGISTRATION_FAILED", details={"reason": "Something went wrong with the request", "code": "CONNECTOR_UPSTREAM_ERROR"}
      )

    monkeypatch.setattr(invoices, "register_peppol_participant", register)
    response = await client.post("/settings/peppol")
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == "PEPPOL_REGISTRATION_FAILED"
    assert error["details"] == {"reason": "Something went wrong with the request", "code": "CONNECTOR_UPSTREAM_ERROR"}

  @pytest.mark.needs_stub(PEPPOL_DEREGISTER)
  async def test_delete_withdraws_the_identifier_and_404s_when_nothing_is_live(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, transport: FakeTransport
  ) -> None:
    await seed_registration(session, company, user)
    ok = await client.delete("/settings/peppol")
    assert ok.status_code == 200
    assert ok.json()["data"]["registration"]["status"] == "deregistered"
    assert transport.unregistered == [{"scheme": "0007", "identifier": "5595386219"}]
    missing = await client.delete("/settings/peppol")
    assert missing.status_code == 404

  async def test_delete_closes_the_row_when_the_hosted_side_does_not_hold_the_identifier_and_maps_other_failures(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, transport: FakeTransport, registry: None, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    results = [
      invoices.PeppolDeregistration(
        ok=True,
        registration={**REGISTERED_ROW, "status": "deregistered", "deregistered_at": "2026-09-10T12:00:00.000Z", "last_error_code": "CONNECTOR_NOT_OWNED"},
      ),
      invoices.PeppolDeregistration(ok=False, code="PEPPOL_REGISTRATION_FAILED", reason="CONNECTOR_RATE_LIMITED", detail="slow down"),
    ]

    async def deregister(session: AsyncSession, company_id: UUID, used: Any) -> invoices.PeppolDeregistration:
      assert used is transport
      return results.pop(0)

    monkeypatch.setattr(invoices, "deregister_company_from_peppol_receiving", deregister)
    await seed_access(session, company)
    closed = await client.delete("/settings/peppol")
    assert closed.status_code == 200
    registration = closed.json()["data"]["registration"]
    assert (registration["status"], registration["last_error_code"]) == ("deregistered", "CONNECTOR_NOT_OWNED")
    # The company switched receiving off: the choice is kept, so a plan that comes back does not republish.
    assert await receive_enabled(session, company) is False
    await session.execute(text("UPDATE peppol_access SET receive_enabled = true WHERE company_id = :c"), {"c": company})
    failed = await client.delete("/settings/peppol")
    assert failed.status_code == 502
    error = failed.json()["error"]
    assert error["code"] == "PEPPOL_REGISTRATION_FAILED"
    assert error["details"] == {"reason": "slow down", "code": "CONNECTOR_RATE_LIMITED"}
    # A failed withdrawal records no choice.
    assert await receive_enabled(session, company) is True


async def receive_enabled(session: AsyncSession, company_id: UUID) -> Any:
  return (await session.execute(text("SELECT receive_enabled FROM peppol_access WHERE company_id = :c"), {"c": company_id})).scalar_one()


# ── POST /settings/peppol/access ─────────────────────────────────────────────────────────────────────────────


@pytest.fixture
def operator_mail(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
  """The e-mail service and support recipient (Accounted mocked both)."""
  from api.mailer import service as mailer

  sent: list[Any] = []

  class Service:
    def is_configured(self) -> bool:
      return True

    async def send_email(self, options: Any) -> Any:
      sent.append(options)
      return mailer.SendEmailResult(success=True)

  monkeypatch.setattr(mailer, "get_email_service", lambda: Service())
  monkeypatch.setattr("api.settings.settings.SUPPORT_RECIPIENT_EMAIL", "support@example.test", raising=False)
  return sent


async def kund_ab(session: AsyncSession, user: User, company_id: UUID) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, user_id, company_name, org_number, entity_type) VALUES (:c, :u, 'Kund AB', '556677-8899', 'aktiebolag')"),
    {"c": company_id, "u": user.id},
  )


async def paying(session: AsyncSession, company_id: UUID) -> None:
  """A company on a paid plan (the plan rule's peppolCompanyPays)."""
  await session.execute(
    text("INSERT INTO company_subscriptions (company_id, plan, status) VALUES (:c, 'standard', 'active')"),
    {"c": company_id},
  )


async def access_rows(session: AsyncSession, company_id: UUID) -> list[Any]:
  return (await session.execute(text("SELECT status, request_note FROM peppol_access WHERE company_id = :c"), {"c": company_id})).all()


class TestPeppolAccess:
  async def test_returns_401_when_not_authenticated(self, app: FastAPI) -> None:
    assert (await anonymous(app, "POST", "/settings/peppol/access", json={})).status_code == 401

  @pytest.mark.needs_stub("api.invoices.service.peppol_access_request_schema")
  async def test_rejects_an_oversized_note(self, client: httpx.AsyncClient, company: UUID) -> None:
    assert (await client.post("/settings/peppol/access", json={"note": "x" * 2001})).status_code == 400

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_refuses_the_sandbox(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("UPDATE companies SET is_sandbox = true WHERE id = :c"), {"c": company})
    response = await client.post("/settings/peppol/access", json={})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PEPPOL_SANDBOX_NOT_ALLOWED"

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_switches_peppol_on_at_once_for_a_paying_company_with_its_receiving_choice_and_mails_nobody(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, operator_mail: list[Any]
  ) -> None:
    await kund_ab(session, user, company)
    await paying(session, company)
    response = await client.post("/settings/peppol/access", json={"note": "Vi fakturerar Region Skåne", "wants_receiving": True})
    assert response.status_code == 201
    access = response.json()["data"]["access"]
    assert (access["status"], access["send_enabled"], access["receive_enabled"]) == ("enabled", True, True)
    assert response.json()["data"]["plan_required"] is False
    assert operator_mail == []
    assert [r.request_note for r in await access_rows(session, company)] == ["Vi fakturerar Region Skåne"]

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_keeps_the_request_of_a_company_without_a_paid_plan_says_so_and_mails_the_person_who_asked(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, operator_mail: list[Any]
  ) -> None:
    await kund_ab(session, user, company)
    response = await client.post("/settings/peppol/access", json={"note": "Vi fakturerar Region Skåne", "wants_receiving": True})
    assert response.status_code == 201
    assert (response.json()["data"]["access"]["status"], response.json()["data"]["access"]["send_enabled"]) == ("requested", False)
    assert response.json()["data"]["plan_required"] is True
    [mail] = operator_mail
    assert mail.subject == "Peppol kräver ett betalt abonnemang"
    assert "Kund AB" in mail.text and "/settings/billing" in mail.text

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_still_answers_the_request_when_the_mail_fails_the_page_says_the_same(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    from api.mailer import service as mailer

    class Down:
      def is_configured(self) -> bool:
        return True

      async def send_email(self, _options: Any) -> Any:
        raise RuntimeError("provider down")

    monkeypatch.setattr(mailer, "get_email_service", lambda: Down())
    await kund_ab(session, user, company)
    response = await client.post("/settings/peppol/access", json={})
    assert response.status_code == 201
    assert response.json()["data"]["plan_required"] is True

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_refuses_again_a_company_the_operators_switched_off(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, operator_mail: list[Any]
  ) -> None:
    await kund_ab(session, user, company)
    await session.execute(
      text("INSERT INTO peppol_access (company_id, status, requested_at, requested_by, disabled_at) VALUES (:c, 'disabled', now(), :u, now())"),
      {"c": company, "u": user.id},
    )
    response = await client.post("/settings/peppol/access", json={})
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "PEPPOL_ACCESS_DISABLED"
    assert [r.status for r in await access_rows(session, company)] == ["disabled"]

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_refuses_a_sole_trader_identified_by_personnummer(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, operator_mail: list[Any]
  ) -> None:
    await session.execute(
      text(
        "INSERT INTO company_settings (company_id, user_id, company_name, org_number, entity_type) VALUES (:c, :u, 'Firma', '800101-1234', 'enskild_firma')"
      ),
      {"c": company, "u": user.id},
    )
    response = await client.post("/settings/peppol/access", json={"wants_receiving": True})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PEPPOL_REGISTRATION_PERSONAL_NUMBER"
    assert await access_rows(session, company) == []
    assert operator_mail == []

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_refuses_an_enskild_firma_by_its_legal_form(self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID) -> None:
    await session.execute(
      text(
        "INSERT INTO company_settings (company_id, user_id, company_name, org_number, entity_type) VALUES (:c, :u, 'Firma', '198001011234', 'enskild_firma')"
      ),
      {"c": company, "u": user.id},
    )
    response = await client.post("/settings/peppol/access", json={})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PEPPOL_REGISTRATION_PERSONAL_NUMBER"
    assert await access_rows(session, company) == []

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_refuses_a_company_without_settings_as_missing_an_organisation_number(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID
  ) -> None:
    response = await client.post("/settings/peppol/access", json={})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED"
    assert await access_rows(session, company) == []

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_answers_a_failed_settings_read_as_a_server_error_and_records_nothing(
    self, client: httpx.AsyncClient, session: AsyncSession, company: UUID, operator_mail: list[Any]
  ) -> None:
    await session.execute(text("ALTER TABLE company_settings RENAME TO company_settings_gone"))
    response = await client.post("/settings/peppol/access", json={"wants_receiving": True})
    assert response.status_code == 500
    assert await access_rows(session, company) == []
    assert operator_mail == []

  @pytest.mark.needs_stub(PEPPOL_ACCESS)
  async def test_is_idempotent_for_a_repeated_request_and_409_when_already_enabled(
    self, client: httpx.AsyncClient, session: AsyncSession, user: User, company: UUID, operator_mail: list[Any]
  ) -> None:
    await session.execute(
      text("INSERT INTO company_settings (company_id, user_id, company_name, org_number, entity_type) VALUES (:c, :u, 'Kund AB', '556677-8899', 'aktiebolag')"),
      {"c": company, "u": user.id},
    )
    await session.execute(
      text("INSERT INTO peppol_access (company_id, status, requested_at, requested_by) VALUES (:c, 'requested', now(), :u)"), {"c": company, "u": user.id}
    )
    again = await client.post("/settings/peppol/access", json={})
    assert again.status_code == 200
    assert operator_mail == []
    await session.execute(text("UPDATE peppol_access SET status = 'enabled', enabled_at = now() WHERE company_id = :c"), {"c": company})
    enabled = await client.post("/settings/peppol/access", json={})
    assert enabled.status_code == 409
    assert enabled.json()["error"]["code"] == "PEPPOL_ACCESS_ALREADY_ENABLED"
