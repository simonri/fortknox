"""Port of src/extensions/general/email/__tests__/sending-domains.test.ts (api.mail.sending_domains): Resend is faked at
`resend_request`, the rows are real. Where the TS asserted the calls it made on its two Supabase clients, these read the
stored row; the requests run as the signed-in owner, so a verification-state write that did not go through the service
role is refused by the tenant guard trigger."""

import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from api.common.db.context import DBContext, set_session_context
from api.common.errors import get_error_message
from api.common.structured_errors import get_error_entry
from api.mail import repository
from api.mail import sending_domains as sd
from api.mail.sending_domains import SendingDomainDone, SendingDomainRefused
from api.supplier_invoices.resend_inbound import ResendResult
from api.tests.banking.enable_banking_harness import RecordingLog
from api.tests.channels.conftest import FakeResend, domain_row, insert_domain
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

# Resend's 403 when the account has used every domain its plan includes. The wording is not documented; only the shape
# (403 validation_error) is relied on.
PLAN_LIMIT_ERROR = {"name": "validation_error", "statusCode": 403, "message": "You have reached the maximum number of domains included in your plan."}
REGISTERED_ALREADY_ERROR = {"name": "validation_error", "statusCode": 403, "message": "The hansbolag.example domain has been registered already"}
# What Resend answers on an outage-shaped failure; its text must never reach the customer.
PROVIDER_OUTAGE = {"name": "application_error", "statusCode": 500, "message": "Internal server error at provider"}
NOT_FOUND = {"name": "not_found", "statusCode": 404, "message": "Domain not found"}
RATE_LIMITED = {"name": "rate_limit_exceeded", "statusCode": 429, "message": "Too many requests"}

DKIM_RECORD = {"record": "DKIM", "name": "resend._domainkey.hansbolag.example", "value": "p=MIGf...", "type": "TXT", "ttl": "Auto", "status": "not_started"}
SENDING_ONLY = {"sending": "enabled", "receiving": "disabled"}
ALL_CODES = [
  sd.SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT,
  sd.SENDING_DOMAIN_CLAIM_PROVIDER_ERROR,
  sd.SENDING_DOMAIN_VERIFY_PROVIDER_ERROR,
  sd.SENDING_DOMAIN_VERIFY_PROVIDER_DOMAIN_MISSING,
  sd.SENDING_DOMAIN_REMOVE_PROVIDER_ERROR,
]


def ok(**data: Any) -> ResendResult:
  return ResendResult(data={"id": "rd_1", "name": "hansbolag.example", "records": [], "capabilities": SENDING_ONLY, **data})


def refused(error: dict[str, Any]) -> ResendResult:
  return ResendResult(error=error)


def registry_refusal(code: str) -> SendingDomainRefused:
  entry = get_error_entry(code)
  assert entry is not None
  return SendingDomainRefused(status=entry.http_status, code=code, error=entry.message_sv)


@pytest_asyncio.fixture
async def world(session: AsyncSession, resend: FakeResend, domain_log: RecordingLog) -> SimpleNamespace:
  """An owner signed in to the company."""
  user = await insert_user(session)
  company = await insert_company(session, user)
  await insert_company_member(session, company, user, "owner")
  await set_session_context(session, DBContext(user_id=user, company_id=company, actor_type="user"))
  return SimpleNamespace(session=session, user=user, company=company, resend=resend, log=domain_log)


async def claim(w: SimpleNamespace, domain: str = "hansbolag.example") -> sd.SendingDomainResult:
  return await sd.claim_sending_domain(w.session, w.company, w.user, domain)


async def check(w: SimpleNamespace) -> sd.SendingDomainResult:
  return await sd.check_sending_domain_verification(w.session, w.company)


async def remove(w: SimpleNamespace) -> sd.SendingDomainResult:
  return await sd.remove_sending_domain(w.session, w.company, w.user)


def refusal(result: sd.SendingDomainResult) -> SendingDomainRefused:
  assert isinstance(result, SendingDomainRefused)
  return result


def logged(log: RecordingLog) -> list[tuple[str, dict[str, Any]]]:
  return log.calls["error"]


def failing(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
  """That repository write answers a database error."""

  async def fail(*_: Any) -> repository.Fetched:
    return repository.Fetched(rows=[], error={"message": "db down"})

  monkeypatch.setattr(repository, name, fail)


class TestValidateClaimableSendingDomain:
  async def test_blocks_public_mailbox_providers(self) -> None:
    assert "Publika" in (sd.validate_claimable_sending_domain("gmail.com") or "")

  @pytest.mark.parametrize("domain", ["platform.example", "mail.platform.example", "inbox.platform.example", "app.platform.example"])
  async def test_blocks_the_platforms_own_domains_and_subdomains(self, resend: FakeResend, domain: str) -> None:
    assert "reserverad" in (sd.validate_claimable_sending_domain(domain) or "")

  async def test_allows_an_ordinary_company_domain(self, resend: FakeResend) -> None:
    assert sd.validate_claimable_sending_domain("hansbolag.example") is None


async def test_maps_resend_statuses() -> None:
  assert {s: sd.map_resend_sending_status(s) for s in ("verified", "temporary_failure", "failed", "partially_failed")} == {
    "verified": "verified",
    "temporary_failure": "verified",
    "failed": "failed",
    "partially_failed": "failed",
  }
  assert {sd.map_resend_sending_status(s) for s in ("pending", "not_started", "partially_verified")} == {"pending"}


async def test_the_sending_only_profile_rejects_receiving_or_unknown() -> None:
  assert sd.is_sending_only_profile(SENDING_ONLY) is True
  assert sd.is_sending_only_profile({"sending": "enabled", "receiving": "enabled"}) is False
  assert sd.is_sending_only_profile({"sending": "disabled", "receiving": "enabled"}) is False
  assert sd.is_sending_only_profile(None) is False


class TestClassifyDomainCreateError:
  async def test_reads_a_403_validation_error_as_the_plan_cap_whatever_its_wording(self) -> None:
    assert sd.classify_domain_create_error(PLAN_LIMIT_ERROR) == "plan_limit"
    assert sd.classify_domain_create_error({**PLAN_LIMIT_ERROR, "message": "Domain limit reached for the Pro plan (10)."}) == "plan_limit"

  async def test_reads_registered_already_and_the_older_already_exists_as_a_conflict(self) -> None:
    assert sd.classify_domain_create_error(REGISTERED_ALREADY_ERROR) == "already_registered"
    assert sd.classify_domain_create_error({"message": "Domain already exists"}) == "already_registered"

  @pytest.mark.parametrize(
    "error",
    [
      RATE_LIMITED,
      {"name": "invalid_api_key", "statusCode": 403, "message": "API key is invalid"},
      {"name": "validation_error", "statusCode": 422, "message": "Invalid domain name"},
      {"name": "application_error", "statusCode": None, "message": "Unable to fetch data."},
      None,
    ],
  )
  async def test_leaves_every_other_refusal_unclassified(self, error: dict[str, Any] | None) -> None:
    assert sd.classify_domain_create_error(error) == "other"


class TestClaimSendingDomain:
  async def test_rejects_an_invalid_domain_without_touching_the_db_or_resend(self, world: SimpleNamespace) -> None:
    result = refusal(await claim(world, "nodots"))
    assert (result.status, "Ogiltig" in result.error) == (400, True)
    assert await domain_row(world.session, world.company) is None
    assert world.resend.calls == []

  async def test_rejects_a_reserved_domain(self, world: SimpleNamespace) -> None:
    assert refusal(await claim(world, "platform.example")).status == 400
    assert world.resend.calls == []

  async def test_inserts_the_row_registers_a_sending_only_domain_and_stores_the_dns_records(self, world: SimpleNamespace) -> None:
    # As the signed-in owner: the guard trigger lets the records and the Resend id through only as the service role.
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", ok(status="not_started", records=[DKIM_RECORD]))

    result = await claim(world, "HansBolag.example")

    assert isinstance(result, SendingDomainDone)
    assert world.resend.called("create") == [
      (None, {"name": "hansbolag.example", "region": "eu-west-1", "capabilities": {"sending": "enabled", "receiving": "disabled"}})
    ]
    row = await domain_row(world.session, world.company)
    assert row is not None
    assert (row["domain"], row["resend_domain_id"], row["dns_records"], row["status"]) == ("hansbolag.example", "rd_1", [DKIM_RECORD], "pending")
    assert (row["verified_at"], row["last_checked_at"] is not None) == (None, True)
    assert result.data["id"] == row["id"]

  async def test_the_verification_write_leaves_the_session_acting_as_the_user(self, world: SimpleNamespace) -> None:
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", ok(status="not_started", records=[DKIM_RECORD]))
    assert (await claim(world)).ok
    assert await world.session.scalar(text("SELECT current_setting('app.user_id', true)")) == str(world.user)

  async def test_binds_only_the_row_that_still_carries_the_domain_and_no_resend_id(self, world: SimpleNamespace) -> None:
    # A concurrent delete and re-insert under the same id matches nothing.
    row = await insert_domain(world.session, world.company, resend_domain_id=None)
    values = {"resend_domain_id": "rd_2", "status": "pending"}
    other = await repository.bind_resend_domain(world.session, world.company, row["id"], "annan.example", values)
    assert other.error is not None
    assert (await repository.bind_resend_domain(world.session, world.company, row["id"], "hansbolag.example", values)).error is None
    again = await repository.bind_resend_domain(world.session, world.company, row["id"], "hansbolag.example", {**values, "resend_domain_id": "rd_3"})
    assert again.error is not None
    assert (await domain_row(world.session, world.company) or {})["resend_domain_id"] == "rd_2"

  async def test_maps_a_unique_violation_on_company_id_to_a_409_about_the_existing_domain(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company, domain="forsta.example")
    result = refusal(await claim(world))
    assert (result.status, "redan en avsändardomän" in result.error) == (409, True)
    assert world.resend.calls == []

  async def test_a_domain_another_company_holds_is_a_409(self, world: SimpleNamespace) -> None:
    other = await insert_company(world.session, await insert_user(world.session))
    await insert_domain(world.session, other)
    assert await claim(world) == SendingDomainRefused(409, "Domänen är redan registrerad.")

  @pytest.mark.parametrize("error", [{"message": "Domain already exists"}, REGISTERED_ALREADY_ERROR])
  async def test_never_adopts_an_existing_resend_domain(self, world: SimpleNamespace, error: dict[str, Any]) -> None:
    world.resend.on("create", refused(error))
    result = refusal(await claim(world))
    assert (result.status, "finns redan" in result.error, result.code) == (409, True, None)
    assert [op for op, *_ in world.resend.calls] == ["create"]
    assert await domain_row(world.session, world.company) is None
    assert logged(world.log) == []

  async def test_at_the_plan_cap_rolls_back_tells_the_customer_in_swedish_and_alerts(self, world: SimpleNamespace) -> None:
    world.resend.on("create", refused(PLAN_LIMIT_ERROR))

    result = refusal(await claim(world))

    assert result == registry_refusal(sd.SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT)
    assert result.status == 503
    assert "från vår adress" in result.error
    assert PLAN_LIMIT_ERROR["message"] not in result.error
    # The row the claim inserted is gone again; nothing was created in Resend.
    assert await domain_row(world.session, world.company) is None
    assert [op for op, *_ in world.resend.calls] == ["create"]
    # The operators hear about it: one alert-flagged error with a stable code and Resend's own text for them to read.
    [(_, fields)] = logged(world.log)
    assert fields == {
      "operation": "sending-domain.claim",
      "alert": True,
      "code": sd.SENDING_DOMAIN_CLAIM_PROVIDER_LIMIT,
      "companyId": str(world.company),
      "providerError": "validation_error",
      "providerStatus": 403,
      "providerMessage": PLAN_LIMIT_ERROR["message"],
    }
    # The settings toast maps the same sentence through the app's error mapping unchanged (it is already Swedish).
    assert get_error_message(Exception(result.error)) == result.error

  async def test_any_other_provider_refusal_is_a_502_in_swedish_logged_without_the_alert_flag(self, world: SimpleNamespace) -> None:
    world.resend.on("create", refused(RATE_LIMITED))
    result = refusal(await claim(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_CLAIM_PROVIDER_ERROR)
    assert (result.status, "e-postleverantören" in result.error, "Too many requests" in result.error) == (502, True, False)
    [(_, fields)] = logged(world.log)
    assert (fields["providerStatus"], fields["providerMessage"], "alert" in fields) == (429, "Too many requests", False)

  async def test_removes_the_resend_domain_it_just_created_when_persisting_the_dns_records_fails(
    self, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    failing(monkeypatch, "bind_resend_domain")
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", ok(status="pending"))
    world.resend.on("remove", ResendResult())

    assert await claim(world) == SendingDomainRefused(500, "Kunde inte spara domänen. Försök igen om en stund.")

    assert world.resend.called("remove") == [("rd_1", None)]
    assert await domain_row(world.session, world.company) is None
    # A clean cleanup is not an alert.
    assert not any(fields.get("alert") for _, fields in logged(world.log))

  async def test_a_dns_record_fetch_failure_removes_the_resend_domain_and_the_row(self, world: SimpleNamespace) -> None:
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", refused(PROVIDER_OUTAGE))
    world.resend.on("remove", ResendResult(data={"id": "rd_1", "deleted": True}))

    result = refusal(await claim(world))

    assert result == registry_refusal(sd.SENDING_DOMAIN_CLAIM_PROVIDER_ERROR)
    assert PROVIDER_OUTAGE["message"] not in result.error
    assert world.resend.called("remove") == [("rd_1", None)]
    assert await domain_row(world.session, world.company) is None
    [(_, fields)] = logged(world.log)
    assert (fields["companyId"], fields["providerStatus"], fields["providerMessage"]) == (str(world.company), 500, PROVIDER_OUTAGE["message"])

  async def test_a_raise_after_a_successful_create_removes_the_resend_domain_too(self, world: SimpleNamespace) -> None:
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", RuntimeError("fetch failed: ECONNRESET"))
    world.resend.on("remove", ResendResult(data={"id": "rd_1", "deleted": True}))
    result = refusal(await claim(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_CLAIM_PROVIDER_ERROR)
    assert "ECONNRESET" not in result.error
    assert world.resend.called("remove") == [("rd_1", None)]
    assert await domain_row(world.session, world.company) is None

  async def test_a_refused_cleanup_is_alert_logged_with_the_orphaned_domain_id(self, world: SimpleNamespace) -> None:
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", refused(PROVIDER_OUTAGE))
    world.resend.on("remove", refused(RATE_LIMITED))
    assert await claim(world) == registry_refusal(sd.SENDING_DOMAIN_CLAIM_PROVIDER_ERROR)
    # The row still goes: the customer can claim again; the orphan is ours.
    assert await domain_row(world.session, world.company) is None
    message, fields = logged(world.log)[0]
    assert "could not remove the Resend domain" in message
    assert fields == {
      "operation": "sending-domain.claim.rollback",
      "alert": True,
      "companyId": str(world.company),
      "domain": "hansbolag.example",
      "resendDomainId": "rd_1",
      "providerError": "rate_limit_exceeded",
      "providerStatus": 429,
      "providerMessage": "Too many requests",
    }

  async def test_a_cleanup_that_raises_is_alert_logged_too(self, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> None:
    failing(monkeypatch, "bind_resend_domain")
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", ok(status="pending"))
    world.resend.on("remove", RuntimeError("socket hang up"))
    assert (await claim(world)).ok is False
    message, fields = logged(world.log)[0]
    assert "could not remove the Resend domain" in message
    assert (fields["alert"], fields["resendDomainId"], fields["providerMessage"]) == (True, "rd_1", "socket hang up")

  async def test_a_cleanup_answered_with_404_is_not_an_alert(self, world: SimpleNamespace) -> None:
    world.resend.on("create", ResendResult(data={"id": "rd_1"}))
    world.resend.on("get", refused(PROVIDER_OUTAGE))
    world.resend.on("remove", refused(NOT_FOUND))
    await claim(world)
    assert world.resend.called("remove") == [("rd_1", None)]
    assert not any(fields.get("alert") for _, fields in logged(world.log))


class TestCheckSendingDomainVerification:
  async def test_404s_without_a_row(self, world: SimpleNamespace) -> None:
    assert refusal(await check(world)).status == 404

  async def test_a_row_without_a_resend_domain_is_a_409(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company, resend_domain_id=None)
    assert refusal(await check(world)).status == 409
    assert world.resend.calls == []

  async def test_persists_verified_without_restarting_the_check(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    records = [{**DKIM_RECORD, "status": "verified"}]
    world.resend.on("get", ok(status="verified", records=records))
    result = await check(world)
    assert isinstance(result, SendingDomainDone)
    assert world.resend.called("verify") == []
    assert (result.data["status"], result.data["dns_records"]) == ("verified", records)
    assert isinstance(result.data["verified_at"], datetime)

  async def test_leaves_a_running_resend_check_alone(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    records = [{**DKIM_RECORD, "status": "pending"}]
    world.resend.on("get", ok(status="pending", records=records))
    assert (await check(world)).ok
    assert [op for op, *_ in world.resend.calls] == ["get"]
    row = await domain_row(world.session, world.company) or {}
    assert (row["status"], row["dns_records"]) == ("pending", records)

  @pytest.mark.parametrize("status", ["not_started", "failed", "partially_failed"])
  async def test_starts_a_resend_check_then_stores_what_resend_reports(self, world: SimpleNamespace, status: str) -> None:
    await insert_domain(world.session, world.company, status="failed")
    world.resend.on("get", ok(status=status, records=[DKIM_RECORD]), ok(status="pending", records=[DKIM_RECORD]))
    world.resend.on("verify", ResendResult(data={}))
    assert (await check(world)).ok
    assert [(op, domain_id) for op, domain_id, _ in world.resend.calls] == [("get", "rd_1"), ("verify", "rd_1"), ("get", "rd_1")]
    assert (await domain_row(world.session, world.company) or {})["status"] == "pending"

  async def test_refuses_to_flip_when_resend_reports_a_different_domain_name(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company, domain="platform.example")
    world.resend.on("get", ok(status="verified"))
    assert refusal(await check(world)).status == 409
    assert (await domain_row(world.session, world.company) or {})["last_checked_at"] is None

  async def test_a_resend_failure_answers_in_swedish_under_its_code(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", refused(PROVIDER_OUTAGE))
    result = refusal(await check(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_VERIFY_PROVIDER_ERROR)
    assert PROVIDER_OUTAGE["message"] not in result.error
    assert (await domain_row(world.session, world.company) or {})["last_checked_at"] is None
    [(_, fields)] = logged(world.log)
    assert (fields["operation"], fields["companyId"], fields["providerStatus"], fields["providerMessage"]) == (
      "sending-domain.verify",
      str(world.company),
      500,
      PROVIDER_OUTAGE["message"],
    )

  async def test_a_domain_resend_no_longer_has_points_at_removing_and_adding_it_again(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", refused(NOT_FOUND))
    result = refusal(await check(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_VERIFY_PROVIDER_DOMAIN_MISSING)
    assert (result.status, "Domain not found" in result.error) == (409, False)

  async def test_a_raise_during_the_check_answers_in_swedish(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", RuntimeError("fetch failed: ETIMEDOUT"))
    result = refusal(await check(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_VERIFY_PROVIDER_ERROR)
    assert "ETIMEDOUT" not in result.error

  async def test_refuses_to_flip_a_domain_without_the_sending_capability(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", ok(status="verified", capabilities={"sending": "disabled", "receiving": "enabled"}))
    result = refusal(await check(world))
    assert (result.status, "inte konfigurerad för utskick" in result.error) == (409, True)


class TestUpdateSendingDomainSettings:
  async def update(self, w: SimpleNamespace, patch: dict[str, Any]) -> sd.SendingDomainResult:
    return await sd.update_sending_domain_settings(w.session, w.company, w.user, patch)

  async def test_normalizes_the_local_part_strips_header_characters_and_toggles_enabled(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    assert (await self.update(world, {"sender_local_part": "Ekonomi", "sender_name": "Hans <Bolag>\r\n", "enabled": False})).ok
    row = await domain_row(world.session, world.company) or {}
    assert (row["sender_local_part"], row["sender_name"], row["enabled"]) == ("ekonomi", "Hans Bolag", False)

  async def test_rejects_an_invalid_local_part_with_400(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    assert refusal(await self.update(world, {"sender_local_part": "no spaces"})).status == 400

  async def test_clears_the_sender_name_with_null_and_leaves_the_rest(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company, sender_name="Old", sender_local_part="ekonomi", enabled=False)
    assert (await self.update(world, {"sender_name": None})).ok
    row = await domain_row(world.session, world.company) or {}
    assert (row["sender_name"], row["sender_local_part"], row["enabled"]) == (None, "ekonomi", False)

  async def test_a_name_with_nothing_left_is_refused_and_an_empty_patch_answers_the_row(self, world: SimpleNamespace) -> None:
    row = await insert_domain(world.session, world.company)
    assert await self.update(world, {"sender_name": "<>"}) == SendingDomainRefused(400, "Avsändarnamnet måste vara 1 till 120 tecken.")
    result = await self.update(world, {})
    assert isinstance(result, SendingDomainDone)
    assert result.data["id"] == row["id"]


class TestRemoveSendingDomain:
  async def test_deletes_a_sending_only_resend_domain_then_the_row(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", ok())
    world.resend.on("remove", ResendResult())
    assert await remove(world) == SendingDomainDone({"removed": True})
    assert world.resend.called("remove") == [("rd_1", None)]
    assert await domain_row(world.session, world.company) is None

  async def test_never_deletes_the_platforms_own_sender_domain_from_resend(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company, domain="platform.example", resend_domain_id="rd_platform")
    world.resend.on("get", ok(id="rd_platform", name="platform.example"))
    assert (await remove(world)).ok
    assert world.resend.called("remove") == []

  async def test_a_failed_resend_lookup_keeps_the_row(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", refused(PROVIDER_OUTAGE))
    result = refusal(await remove(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_REMOVE_PROVIDER_ERROR)
    assert PROVIDER_OUTAGE["message"] not in result.error
    assert world.resend.called("remove") == []
    assert await domain_row(world.session, world.company) is not None

  async def test_a_removal_resend_refuses_keeps_the_row_and_logs_the_provider_text(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", ok())
    world.resend.on("remove", refused(PROVIDER_OUTAGE))
    result = refusal(await remove(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_REMOVE_PROVIDER_ERROR)
    assert await domain_row(world.session, world.company) is not None
    [(_, fields)] = logged(world.log)
    assert (fields["operation"], fields["providerMessage"]) == ("sending-domain.remove", PROVIDER_OUTAGE["message"])

  async def test_a_raise_during_removal_keeps_the_row(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", RuntimeError("fetch failed: ECONNREFUSED"))
    result = refusal(await remove(world))
    assert result == registry_refusal(sd.SENDING_DOMAIN_REMOVE_PROVIDER_ERROR)
    assert "ECONNREFUSED" not in result.error
    assert await domain_row(world.session, world.company) is not None

  async def test_drops_the_row_when_resend_already_lost_the_domain(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", refused(NOT_FOUND))
    assert await remove(world) == SendingDomainDone({"removed": True})
    assert world.resend.called("remove") == []
    assert await domain_row(world.session, world.company) is None

  async def test_leaves_a_receiving_capable_resend_domain_alone(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", ok(capabilities={"sending": "enabled", "receiving": "enabled"}))
    assert (await remove(world)).ok
    assert world.resend.called("remove") == []


class TestApplySendingDomainStatusFromWebhook:
  async def test_returns_no_match_for_an_unknown_resend_domain_id(self, world: SimpleNamespace) -> None:
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_other", "status": "verified"}) == "no_match"
    assert world.resend.calls == []

  @pytest.mark.parametrize("step", ["read_by_resend_domain", "store_verification"])
  async def test_returns_error_when_the_lookup_or_the_update_fails(self, world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    await insert_domain(world.session, world.company)
    failing(monkeypatch, step)
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_1", "status": "failed"}) == "error"

  async def test_keeps_the_stored_status_when_resend_names_a_different_domain(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company, domain="platform.example")
    world.resend.on("get", ok())
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_1", "status": "verified"}) == "applied"
    row = await domain_row(world.session, world.company) or {}
    assert (row["status"], row["last_checked_at"] is not None) == ("pending", True)

  async def test_flips_to_verified_only_after_confirming_the_sending_capability(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    world.resend.on("get", ok())
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_1", "status": "verified", "records": [DKIM_RECORD]}) == "applied"
    assert world.resend.called("get") == [("rd_1", None)]
    row = await domain_row(world.session, world.company) or {}
    assert (row["status"], row["dns_records"], row["verified_at"] is not None) == ("verified", [DKIM_RECORD], True)

  async def test_keeps_the_stored_status_and_records_when_resend_cannot_confirm_sending(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    await world.session.execute(text("SELECT set_config('app.user_id', '', true)"))
    await world.session.execute(text("""UPDATE company_sending_domains SET dns_records = '[{"record": "SPF"}]'"""))
    world.resend.on("get", refused({"message": "nope"}))
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_1", "status": "verified"}) == "applied"
    row = await domain_row(world.session, world.company) or {}
    assert (row["status"], row["verified_at"], row["dns_records"]) == ("pending", None, [{"record": "SPF"}])

  async def test_records_a_failed_status_without_calling_resend(self, world: SimpleNamespace) -> None:
    verified_at = datetime(2026, 8, 1, tzinfo=UTC)
    await insert_domain(world.session, world.company, status="verified", verified_at=verified_at)
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_1", "status": "failed"}) == "applied"
    assert world.resend.calls == []
    row = await domain_row(world.session, world.company) or {}
    assert (row["status"], row["verified_at"]) == ("failed", verified_at)

  async def test_an_event_without_a_status_leaves_the_domain_pending(self, world: SimpleNamespace) -> None:
    await insert_domain(world.session, world.company)
    assert await sd.apply_sending_domain_status_from_webhook(world.session, {"id": "rd_1"}) == "applied"
    assert (await domain_row(world.session, world.company) or {})["status"] == "pending"


@pytest.mark.parametrize("code", ALL_CODES)
async def test_every_provider_code_has_a_swedish_sentence_the_settings_toast_shows_unchanged(code: str) -> None:
  entry = get_error_entry(code)
  assert entry is not None
  assert entry.message_en
  # The page throws new Error(json.error) and maps it for the toast.
  assert get_error_message(Exception(entry.message_sv)) == entry.message_sv


async def test_a_plain_members_claim_is_refused_before_resend(world: SimpleNamespace) -> None:
  # The company_sending_domains_insert policy: the claim's first statement was the caller's own insert.
  member: UUID = await insert_user(world.session)
  await insert_company_member(world.session, world.company, member, "member")
  result = refusal(await sd.claim_sending_domain(world.session, world.company, member, "hansbolag.example"))
  assert result.status == 500
  assert re.search("row-level security", logged(world.log)[0][1]["dbError"])
  assert world.resend.calls == []
