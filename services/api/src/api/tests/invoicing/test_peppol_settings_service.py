"""The port's own cases for api.invoices.peppol_settings_service (src/lib/invoices/peppol-settings-service.ts has no
test file of its own: Accounted covered it through the settings routes, tenancy's test_peppol_routes.py, and the v1
doors, public_api's peppol-company-ops tests). The gates in their order, the dry-run previews and the operator mail,
over real company_settings, peppol_access and peppol_registrations rows."""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.common.zod import ZodValidationError
from api.invoices import peppol_settings_service as svc
from api.invoices import service as invoices_service
from api.invoices.service import PeppolOperationContext
from api.mailer import service as mailer_service
from api.models.user import User
from api.settings import settings
from api.tests.invoicing.conftest import upsert_settings
from api.tests.invoicing.peppol_rows import insert_registration
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

COMPANY = {"org_number": "559538-6219", "company_name": "Arcim Technology AB", "vat_number": "SE559538621901", "city": "Stockholm", "country": "SE"}


class ReceivingTransport:
  provider = "qvalia"
  tenant_id = "SE5595386219"

  async def register_recipient(self, request: Any) -> Any:
    raise AssertionError("a dry run never reaches the access point")


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> ReceivingTransport:
  fake = ReceivingTransport()
  monkeypatch.setattr(invoices_service, "resolve_peppol_transport", lambda: fake)
  return fake


@pytest.fixture(autouse=True)
def _no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "PEPPOL_TRANSPORT_PROVIDER", "")
  monkeypatch.setattr(invoices_service, "resolve_peppol_transport", lambda: None)


def ctx(session: AsyncSession, company: UUID, user: User) -> PeppolOperationContext:
  return PeppolOperationContext(session=session, company_id=company, user_id=user.id, log=structlog.get_logger("test"))


async def grant(session: AsyncSession, company: UUID, *, status: str = "enabled", receive_enabled: bool = True) -> None:
  await session.execute(
    text("INSERT INTO peppol_access (company_id, status, max_sends, receive_enabled, enabled_at) VALUES (:c, :s, 50, :r, now())"),
    {"c": company, "s": status, "r": receive_enabled},
  )


class Mail:
  def __init__(self) -> None:
    self.configured = True
    self.sent: list[Any] = []

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: Any) -> Any:
    self.sent.append(options)
    return mailer_service.SendEmailResult(success=True)


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mail:
  fake = Mail()
  monkeypatch.setattr(mailer_service, "get_email_service", lambda: fake)
  monkeypatch.setattr(settings, "SUPPORT_RECIPIENT_EMAIL", "support@example.test")
  return fake


class TestRegistrationStatus:
  async def test_tells_the_truth_when_no_access_point_is_switched_on(self, session: AsyncSession, company: UUID, user: User) -> None:
    outcome = await svc.get_peppol_registration_status(ctx(session, company, user))
    assert outcome.ok
    data = outcome.data
    assert data["transport"] == {"available": False, "provider": None, "reason": "provider_selection_required"}
    assert data["receiving_supported"] is False
    assert (data["access"]["status"], data["access"]["send_enabled"]) == ("none", False)
    assert data["participant"] == {"ok": False, "code": "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED"}
    assert data["registration"] is None

  async def test_reports_an_eligible_company_and_its_live_registration(
    self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport
  ) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    await insert_registration(session, company, user.id)
    data = (await svc.get_peppol_registration_status(ctx(session, company, user))).data
    assert data["receiving_supported"] is True
    assert data["participant"] == {"ok": True, "code": None}
    assert (data["registration"]["status"], data["registration"]["participant_identifier"]) == ("registered", "5595386219")


class TestRegisterPeppolParticipant:
  async def test_refuses_without_an_access_point(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_TRANSPORT_UNAVAILABLE"

  async def test_refuses_the_sandbox(self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport) -> None:
    await upsert_settings(session, company, user.id, is_sandbox=True, **COMPANY)
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_SANDBOX_NOT_ALLOWED"

  async def test_refuses_receiving_without_a_grant_and_without_the_receiving_flag(
    self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport
  ) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_ACCESS_REQUIRED"
    await grant(session, company, receive_enabled=False)
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_RECEIVING_NOT_ENABLED"

  async def test_refuses_a_company_without_settings(self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport) -> None:
    await grant(session, company)
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "INVOICE_SEND_COMPANY_SETTINGS_MISSING"

  async def test_a_dry_run_previews_the_registration_without_the_network(
    self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport
  ) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    await grant(session, company)
    outcome = await svc.register_peppol_participant(ctx(session, company, user), dry_run=True)
    assert (outcome.ok, outcome.dry_run) == (True, True)
    preview = outcome.preview
    assert preview["participant"] == {"scheme": "0007", "identifier": "5595386219"}
    assert preview["participant_id"] == "0007:5595386219"
    assert preview["business_card"] == {
      "companyName": "Arcim Technology AB",
      "countryCode": "SE",
      "geographicalInformation": "Stockholm",
      "vatNumber": "SE559538621901",
      "orgNumber": "5595386219",
    }
    assert len(preview["document_types"]) == 2
    assert (preview["transport_provider"], preview["existing_registration_status"], preview["action"], preview["network_call"]) == (
      "qvalia",
      None,
      "register",
      "on_commit",
    )

  async def test_a_dry_run_of_a_registered_company_republishes(self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    await grant(session, company)
    await insert_registration(session, company, user.id)
    preview = (await svc.register_peppol_participant(ctx(session, company, user), dry_run=True)).preview
    assert (preview["existing_registration_status"], preview["action"]) == ("registered", "republish")

  async def test_a_dry_run_refuses_a_personnummer_company(self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport) -> None:
    await upsert_settings(session, company, user.id, **{**COMPANY, "org_number": "800101-1234"})
    await grant(session, company)
    assert (await svc.register_peppol_participant(ctx(session, company, user), dry_run=True)).code == "PEPPOL_REGISTRATION_PERSONAL_NUMBER"


class TestRequestPeppolAccess:
  async def test_the_body_schema_trims_the_note_and_caps_it_at_1800_characters(self) -> None:
    body = svc.PeppolAccessRequestSchema.model_validate({"note": "  Region Skåne  ", "wants_receiving": True})
    assert (body.note, body.wants_receiving) == ("Region Skåne", True)
    with pytest.raises((ZodValidationError, ValueError)):
      svc.PeppolAccessRequestSchema.model_validate({"note": "x" * 1801})

  async def test_records_the_request_and_mails_the_operators(self, session: AsyncSession, company: UUID, user: User, mail: Mail) -> None:
    await upsert_settings(session, company, user.id, company_name="Kund AB", org_number="556677-8899", entity_type="aktiebolag")
    body = svc.PeppolAccessRequestSchema.model_validate({"note": "Vi fakturerar Region Skåne", "wants_receiving": True})
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), body, requester_email="owner@example.test")
    assert (outcome.ok, outcome.created) == (True, True)
    assert (outcome.data["created"], outcome.data["access"]["status"], outcome.data["access"]["send_enabled"]) == (True, "requested", False)
    [sent] = mail.sent
    assert sent.to == "support@example.test"
    assert sent.reply_to == "owner@example.test"
    assert sent.subject == "[fortknox peppol] Åtkomstbegäran (+ mottagning): Kund AB"
    assert "[vill ta emot e-fakturor] Vi fakturerar Region Skåne" in sent.text
    assert f"enable {company} --max-sends 10 --receive" in sent.text
    assert "<p><strong>Bolag:</strong> Kund AB (556677-8899)</p>" in sent.html
    note = await session.scalar(text("SELECT request_note FROM peppol_access WHERE company_id = :c"), {"c": company})
    assert note == "[vill ta emot e-fakturor] Vi fakturerar Region Skåne"

  async def test_a_repeated_request_mails_nobody(self, session: AsyncSession, company: UUID, user: User, mail: Mail) -> None:
    await upsert_settings(session, company, user.id, company_name="Kund AB", org_number="556677-8899", entity_type="aktiebolag")
    await grant(session, company, status="requested")
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), svc.PeppolAccessRequestSchema.model_validate({}))
    assert (outcome.ok, outcome.created) == (True, False)
    assert mail.sent == []

  async def test_refuses_an_ineligible_company_and_one_without_settings(self, session: AsyncSession, company: UUID, user: User, mail: Mail) -> None:
    body = svc.PeppolAccessRequestSchema.model_validate({})
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body)).code == "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED"
    await upsert_settings(session, company, user.id, company_name="Firma", org_number="800101-1234", entity_type="enskild_firma")
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body)).code == "PEPPOL_REGISTRATION_PERSONAL_NUMBER"
    assert mail.sent == []

  async def test_a_dry_run_previews_the_request(self, session: AsyncSession, company: UUID, user: User, mail: Mail) -> None:
    await upsert_settings(session, company, user.id, company_name="Kund AB", org_number="556677-8899", entity_type="aktiebolag")
    body = svc.PeppolAccessRequestSchema.model_validate({"wants_receiving": True})
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), body, dry_run=True)
    assert outcome.preview == {
      "current_status": "none",
      "would_create_request": True,
      "wants_receiving": True,
      "note": "[vill ta emot e-fakturor]",
      "notifies_operators": True,
    }
    assert await session.scalar(text("SELECT count(*) FROM peppol_access WHERE company_id = :c"), {"c": company}) == 0
    await grant(session, company)
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body, dry_run=True)).code == "PEPPOL_ACCESS_ALREADY_ENABLED"
