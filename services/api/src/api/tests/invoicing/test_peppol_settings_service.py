"""The port's own cases for api.invoices.peppol_settings_service (src/lib/invoices/peppol-settings-service.ts has no
test file of its own: Accounted covered it through the settings routes, tenancy's test_peppol_routes.py, and the v1
doors, public_api's peppol-company-ops tests). The gates in their order, the dry-run previews, the plan rule's
answer and the plan-required mail, over real company_settings, peppol_access, capability_grants and
peppol_registrations rows."""

from typing import Any
from uuid import UUID

import pytest
import structlog
from api.agent import service as agent_service
from api.common.zod import ZodValidationError
from api.invoices import peppol_plan_rule, peppol_registration
from api.invoices import peppol_settings_service as svc
from api.invoices import service as invoices_service
from api.invoices.service import OperationOutcome, PeppolOperationContext
from api.mailer import service as mailer_service
from api.models.user import User
from api.notifications import service as notifications
from api.settings import settings
from api.tests.invoicing.conftest import upsert_settings
from api.tests.invoicing.peppol_rows import insert_registration
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

pytestmark = pytest.mark.asyncio

COMPANY = {"org_number": "559538-6219", "company_name": "Arcim Technology AB", "vat_number": "SE559538621901", "city": "Stockholm", "country": "SE"}
KUND = {"company_name": "Kund AB", "org_number": "556677-8899", "entity_type": "aktiebolag"}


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


async def receive_enabled(session: AsyncSession, company: UUID) -> bool:
  return (await session.execute(text("SELECT receive_enabled FROM peppol_access WHERE company_id = :c"), {"c": company})).scalar_one()


async def pay(session: AsyncSession, company: UUID) -> None:
  """A company on a paid plan, as peppol_company_pays reads it."""
  await session.execute(text("INSERT INTO capability_grants (company_id, capability_key, source) VALUES (:c, 'email_send', 'manual')"), {"c": company})


async def no_address(*_args: Any) -> None:
  return None


class Mail:
  def __init__(self) -> None:
    self.failure: str | None = None
    self.configured = True
    self.sent: list[Any] = []

  def is_configured(self) -> bool:
    return self.configured

  async def send_email(self, options: Any) -> Any:
    if self.failure == "raises":
      raise RuntimeError("provider down")
    if self.failure == "refused":
      return mailer_service.SendEmailResult(success=False, error="bounced")
    self.sent.append(options)
    return mailer_service.SendEmailResult(success=True)


@pytest.fixture
def mail(monkeypatch: pytest.MonkeyPatch) -> Mail:
  fake = Mail()
  monkeypatch.setattr(mailer_service, "get_email_service", lambda: fake)

  async def member_email(*_args: Any) -> str:
    return "asker@example.test"

  monkeypatch.setattr(notifications, "resolve_member_email", member_email)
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
    assert data["plan_required"] is True
    await pay(session, company)
    assert (await svc.get_peppol_registration_status(ctx(session, company, user))).data["plan_required"] is False

  async def test_a_company_that_has_peppol_or_was_switched_off_needs_no_plan_to_be_told_about(self, session: AsyncSession, company: UUID, user: User) -> None:
    await grant(session, company)
    assert (await svc.get_peppol_registration_status(ctx(session, company, user))).data["plan_required"] is False
    await session.execute(text("UPDATE peppol_access SET status = 'disabled', disabled_at = now() WHERE company_id = :c"), {"c": company})
    assert (await svc.get_peppol_registration_status(ctx(session, company, user))).data["plan_required"] is False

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

  async def test_refuses_receiving_without_access(self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_ACCESS_REQUIRED"
    await grant(session, company, status="requested")
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_ACCESS_REQUIRED"

  async def test_a_send_only_company_chooses_receiving_itself_and_the_choice_is_recorded_before_the_network(
    self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    await grant(session, company, receive_enabled=False)
    seen: list[bool] = []

    async def register(session: AsyncSession, company_id: UUID, *_args: Any) -> Any:
      seen.append(await receive_enabled(session, company_id))
      return peppol_registration.PeppolRegistrationResult(ok=False, code="PEPPOL_REGISTRATION_FAILED", reason="CONNECTOR_UNREACHABLE")

    monkeypatch.setattr(peppol_registration, "register_company_for_peppol_receiving", register)
    # A preview records nothing.
    assert (await svc.register_peppol_participant(ctx(session, company, user), dry_run=True)).ok
    assert await receive_enabled(session, company) is False
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_REGISTRATION_FAILED"
    assert seen == [True]
    # The choice stays when the access point does not answer.
    assert await receive_enabled(session, company) is True

  async def test_publishes_nothing_when_access_was_paused_since_it_was_read(
    self, session: AsyncSession, company: UUID, user: User, transport: ReceivingTransport, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await upsert_settings(session, company, user.id, **COMPANY)
    await grant(session, company, receive_enabled=False)
    real = svc._read_participant_settings

    async def paused_meanwhile(ctx: PeppolOperationContext) -> Any:
      await session.execute(text("UPDATE peppol_access SET status = 'requested' WHERE company_id = :c"), {"c": company})
      return await real(ctx)

    monkeypatch.setattr(svc, "_read_participant_settings", paused_meanwhile)
    # ReceivingTransport.register_recipient raises if it is reached.
    assert (await svc.register_peppol_participant(ctx(session, company, user))).code == "PEPPOL_ACCESS_REQUIRED"
    assert await receive_enabled(session, company) is False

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

  async def test_a_paying_company_has_peppol_at_once_with_its_receiving_choice_and_nobody_is_mailed(
    self, session: AsyncSession, company: UUID, user: User, mail: Mail
  ) -> None:
    await upsert_settings(session, company, user.id, **KUND)
    await pay(session, company)
    body = svc.PeppolAccessRequestSchema.model_validate({"note": "Vi fakturerar Region Skåne", "wants_receiving": True})
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), body)
    assert (outcome.ok, outcome.created) == (True, True)
    access = outcome.data["access"]
    assert (outcome.data["created"], outcome.data["plan_required"]) == (True, False)
    assert (access["status"], access["send_enabled"], access["receive_enabled"], access["max_sends"]) == ("enabled", True, True, 10)
    assert mail.sent == []
    assert await session.scalar(text("SELECT request_note FROM peppol_access WHERE company_id = :c"), {"c": company}) == "Vi fakturerar Region Skåne"

  async def test_a_company_that_does_not_pay_keeps_its_request_and_the_person_who_asked_is_mailed(
    self, session: AsyncSession, company: UUID, user: User, mail: Mail
  ) -> None:
    await upsert_settings(session, company, user.id, **KUND)
    body = svc.PeppolAccessRequestSchema.model_validate({"wants_receiving": True})
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), body)
    assert (outcome.data["created"], outcome.data["plan_required"], outcome.data["access"]["status"]) == (True, True, "requested")
    [sent] = mail.sent
    assert (sent.to, sent.subject) == ("asker@example.test", "Peppol kräver ett betalt abonnemang")
    assert "Kund AB" in sent.text
    assert "/settings/billing" in sent.text
    assert sent.idempotency_key == f"peppol_plan_required:{company}:{user.id}"
    # Asked again, still not paying: the answer says so, and nobody is mailed twice.
    again = await svc.request_peppol_access_for_company(ctx(session, company, user), body)
    assert (again.created, again.data["plan_required"], len(mail.sent)) == (False, True, 1)

  @pytest.mark.parametrize("failure", ["raises", "refused", "no_address", "not_configured"])
  async def test_a_mail_that_does_not_go_never_fails_the_request(
    self, session: AsyncSession, company: UUID, user: User, mail: Mail, monkeypatch: pytest.MonkeyPatch, failure: str
  ) -> None:
    await upsert_settings(session, company, user.id, **KUND)
    mail.configured = failure != "not_configured"
    mail.failure = failure
    if failure == "no_address":
      monkeypatch.setattr(notifications, "resolve_member_email", no_address)
    with capture_logs() as logs:
      outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), svc.PeppolAccessRequestSchema.model_validate({}))
    assert (outcome.ok, outcome.data["plan_required"]) == (True, True)
    assert mail.sent == []
    warned = [entry["reason"] for entry in logs if entry["event"] == "peppol plan-required mail failed"]
    assert warned == {"raises": ["provider down"], "refused": ["bounced"]}.get(failure, [])

  async def test_a_failed_plan_rule_write_is_logged_and_the_request_stands(
    self, session: AsyncSession, company: UUID, user: User, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await upsert_settings(session, company, user.id, **KUND)
    await pay(session, company)
    failed = [{"company_id": str(company), "reason": "boom"}]

    async def refused(*_args: Any, **_kwargs: Any) -> Any:
      return peppol_plan_rule.PeppolPlanRuleResult(failed=failed)

    monkeypatch.setattr(peppol_plan_rule, "apply_peppol_plan_rule", refused)
    with capture_logs() as logs:
      outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), svc.PeppolAccessRequestSchema.model_validate({}))
    assert (outcome.ok, outcome.data["access"]["status"], outcome.data["plan_required"]) == (True, "requested", False)
    assert [entry["failed"] for entry in logs if entry["event"] == "peppol plan rule failed after a request"] == [failed]

  async def test_a_door_that_reserves_receiving_for_admins_refuses_a_members_choice_of_it(
    self, session: AsyncSession, company: UUID, user: User, mail: Mail, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    await upsert_settings(session, company, user.id, **KUND)
    asked: list[str] = []

    async def denied(_session: Any, _user_id: Any, _company_id: Any, message: str) -> OperationOutcome:
      asked.append(message)
      return OperationOutcome(ok=False, code="FORBIDDEN", message_sv=message)

    monkeypatch.setattr(agent_service, "require_company_admin", denied)
    receiving = svc.PeppolAccessRequestSchema.model_validate({"wants_receiving": True})
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), receiving, require_admin_for_receiving=True)
    assert (outcome.ok, outcome.code) == (False, "FORBIDDEN")
    assert asked == ["Bara ägare och administratörer kan välja Peppol-mottagning för bolaget."]
    assert await session.scalar(text("SELECT count(*) FROM peppol_access WHERE company_id = :c"), {"c": company}) == 0
    # Asking for sending alone is any member's.
    sending = svc.PeppolAccessRequestSchema.model_validate({})
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), sending, require_admin_for_receiving=True)).ok
    assert len(asked) == 1

  async def test_refuses_an_ineligible_company_and_one_without_settings(self, session: AsyncSession, company: UUID, user: User, mail: Mail) -> None:
    body = svc.PeppolAccessRequestSchema.model_validate({})
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body)).code == "PEPPOL_REGISTRATION_ORG_NUMBER_REQUIRED"
    await upsert_settings(session, company, user.id, company_name="Firma", org_number="800101-1234", entity_type="enskild_firma")
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body)).code == "PEPPOL_REGISTRATION_PERSONAL_NUMBER"
    assert mail.sent == []

  async def test_a_dry_run_previews_the_request(self, session: AsyncSession, company: UUID, user: User, mail: Mail) -> None:
    await upsert_settings(session, company, user.id, **KUND)
    body = svc.PeppolAccessRequestSchema.model_validate({"wants_receiving": True})
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), body, dry_run=True)
    preview = {"current_status": "none", "would_create_request": True, "wants_receiving": True, "note": None}
    assert outcome.preview == {**preview, "switches_on_now": False, "plan_required": True}
    await pay(session, company)
    outcome = await svc.request_peppol_access_for_company(ctx(session, company, user), body, dry_run=True)
    assert outcome.preview == {**preview, "switches_on_now": True, "plan_required": False}
    assert await session.scalar(text("SELECT count(*) FROM peppol_access WHERE company_id = :c"), {"c": company}) == 0
    assert mail.sent == []
    await grant(session, company)
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body, dry_run=True)).code == "PEPPOL_ACCESS_ALREADY_ENABLED"
    await session.execute(text("UPDATE peppol_access SET status = 'disabled', disabled_at = now() WHERE company_id = :c"), {"c": company})
    assert (await svc.request_peppol_access_for_company(ctx(session, company, user), body, dry_run=True)).code == "PEPPOL_ACCESS_DISABLED"
