"""Port of src/extensions/general/invoice-inbox/__tests__/custom-domains.test.ts (37 cases), purchasing.api.03.

The TS mocked the Resend SDK's `domains` client and fed the company_inbound_domains reads and writes from a queued
Supabase mock. Here Resend is faked at api.supplier_invoices.resend_inbound.resend_request (the REST call the SDK
made: POST/GET/DELETE /domains[/{id}[/verify]]), and the rows are real: a queued unique violation is a row that holds
the company or the domain already, and each case asserts what company_inbound_domains holds afterwards.
RESEND_INBOUND_DOMAIN is FORTKNOX_MAIL_INBOUND_DOMAIN and NEXT_PUBLIC_APP_URL is FORTKNOX_FRONTEND_BASE_URL.
"""

from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import resend_inbound
from api.supplier_invoices.custom_domains import (
  apply_domain_status_from_webhook,
  check_custom_domain_verification,
  claim_custom_domain,
  find_company_for_recipient_domains,
  map_resend_domain_status,
  normalize_inbound_domain,
  remove_custom_domain,
  resolve_claimed_domain_status,
  validate_claimable_domain,
)
from api.supplier_invoices.resend_inbound import ResendResult
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

RECEIVING_RECORD = {
  "record": "Receiving",
  "name": "hansbolag.example",
  "value": "inbound.resend.example",
  "type": "MX",
  "ttl": "Auto",
  "status": "not_started",
  "priority": 10,
}
RECEIVING_ONLY = {"receiving": "enabled", "sending": "disabled"}
SENDING_ONLY = {"receiving": "disabled", "sending": "enabled"}


@dataclass
class DomainsFake:
  """The SDK's resend.domains: one answer per method (create, get, verify, remove, list), and the calls it saw."""

  answers: dict[str, ResendResult] = field(default_factory=dict)
  calls: list[tuple[str, Any]] = field(default_factory=list)

  def on(self, method: str, data: Any = None, error: dict[str, Any] | None = None) -> None:
    self.answers[method] = ResendResult(data=data, error=error)

  def called(self, method: str) -> list[Any]:
    return [arg for m, arg in self.calls if m == method]

  async def __call__(self, http_method: str, path: str, *, json: Any = None, params: dict[str, Any] | None = None) -> ResendResult:
    parts = path.strip("/").split("/")
    if http_method == "POST" and parts == ["domains"]:
      method, arg = "create", json
    elif http_method == "GET" and parts == ["domains"]:
      method, arg = "list", params
    elif http_method == "POST" and len(parts) == 3 and parts[2] == "verify":
      method, arg = "verify", parts[1]
    elif http_method == "GET":
      method, arg = "get", parts[1]
    elif http_method == "DELETE":
      method, arg = "remove", parts[1]
    else:
      raise AssertionError(f"unexpected Resend call {http_method} {path}")
    self.calls.append((method, arg))
    if method not in self.answers:
      raise AssertionError(f"no answer for domains.{method}")
    return self.answers[method]


@pytest.fixture
def domains(monkeypatch: pytest.MonkeyPatch) -> DomainsFake:
  fake = DomainsFake()
  monkeypatch.setattr(resend_inbound, "resend_request", fake)
  monkeypatch.setattr(settings, "RESEND_API_KEY", "test-key")
  return fake


@pytest.fixture(autouse=True)
def _hosts(monkeypatch: pytest.MonkeyPatch) -> None:
  monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "arcim.example")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.gnubok.example")


async def insert_domain(session: AsyncSession, company: UUID, domain: str = "hansbolag.example", **columns: Any) -> str:
  values = {"company_id": company, "domain": domain, "status": "pending", **columns}
  cols = ", ".join(values)
  params = ", ".join(f":{k}" for k in values)
  return str((await session.execute(text(f"INSERT INTO company_inbound_domains ({cols}) VALUES ({params}) RETURNING id"), values)).scalar_one())


async def domain_rows(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  rows = await session.execute(text("SELECT * FROM company_inbound_domains WHERE company_id = :c"), {"c": company})
  return [dict(r) for r in rows.mappings().all()]


class TestNormalizeInboundDomain:
  def test_lowercases_and_strips_trailing_dots(self) -> None:
    assert normalize_inbound_domain("Faktura.HansBolag.SE.") == "faktura.hansbolag.se"

  def test_accepts_a_pasted_url(self) -> None:
    assert normalize_inbound_domain("https://hansbolag.se/kontakt?x=1") == "hansbolag.se"

  def test_accepts_a_pasted_email_address(self) -> None:
    assert normalize_inbound_domain("faktura@hansbolag.se") == "hansbolag.se"

  def test_punycodes_swedish_idn_domains(self) -> None:
    result = normalize_inbound_domain("blåbär.se")
    assert result is not None
    assert result.startswith("xn--")
    assert result.endswith(".se")

  def test_rejects_hostnames_without_a_dot(self) -> None:
    assert normalize_inbound_domain("nodots") is None

  def test_rejects_empty_input(self) -> None:
    assert normalize_inbound_domain("") is None
    assert normalize_inbound_domain("   ") is None

  def test_rejects_ip_addresses(self) -> None:
    assert normalize_inbound_domain("192.168.0.1") is None

  def test_maps_the_domain_as_node_domain_to_ascii_does(self) -> None:
    # Python-only (expected values from Node): domainToASCII applies no strict hyphen rule and percent-decodes.
    assert normalize_inbound_domain("ab--cd.se") == "ab--cd.se"
    assert normalize_inbound_domain("xn--abc.se") == "xn--abc.se"
    assert normalize_inbound_domain("ex%61mple.se") == "example.se"

  def test_trims_as_js_trim_does(self) -> None:
    # Python-only: String.prototype.trim keeps U+001C, which makes the domain invalid (Node answers null).
    assert normalize_inbound_domain("\x1chansbolag.se") is None
    assert normalize_inbound_domain("\ufeffhansbolag.se") == "hansbolag.se"


class TestValidateClaimableDomain:
  def test_blocks_public_mailbox_providers(self) -> None:
    assert validate_claimable_domain("gmail.com") is not None
    assert validate_claimable_domain("outlook.com") is not None

  def test_blocks_the_shared_inbound_domain_and_its_subdomains(self) -> None:
    assert validate_claimable_domain("arcim.example") is not None
    assert validate_claimable_domain("foo.arcim.example") is not None

  def test_blocks_the_app_domain(self) -> None:
    assert validate_claimable_domain("app.gnubok.example") is not None

  def test_allows_a_normal_customer_domain(self) -> None:
    assert validate_claimable_domain("hansbolag.se") is None


class TestMapResendDomainStatus:
  def test_maps_resend_statuses_to_our_three_buckets(self) -> None:
    assert map_resend_domain_status("verified") == "verified"
    # temporary_failure = previously verified, Resend still routing: keep routing.
    assert map_resend_domain_status("temporary_failure") == "verified"
    assert map_resend_domain_status("failed") == "failed"
    assert map_resend_domain_status("pending") == "pending"
    assert map_resend_domain_status("not_started") == "pending"


class TestResolveClaimedDomainStatus:
  def test_forces_an_adopted_orphan_to_pending_even_when_resend_reports_verified(self) -> None:
    # Adopting a domain freed by a deleted company must NOT inherit a stale 'verified': DNS control is re-proven.
    assert resolve_claimed_domain_status(True, "verified") == "pending"
    assert resolve_claimed_domain_status(True, "temporary_failure") == "pending"

  def test_maps_resend_status_normally_for_a_freshly_created_domain(self) -> None:
    assert resolve_claimed_domain_status(False, "pending") == "pending"
    assert resolve_claimed_domain_status(False, "not_started") == "pending"
    assert resolve_claimed_domain_status(False, "verified") == "verified"


@pytest.mark.asyncio
class TestClaimCustomDomain:
  async def test_rejects_an_unparseable_domain_without_touching_the_database(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    result = await claim_custom_domain(session, company, "not a domain!")
    assert (result.ok, result.status) == (False, 400)
    assert domains.calls == []
    assert await domain_rows(session, company) == []

  async def test_rejects_blocked_domains(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    result = await claim_custom_domain(session, company, "gmail.com")
    assert (result.ok, result.status) == (False, 400)

  async def test_registers_the_domain_in_resend_with_receiving_only_capabilities_and_stores_the_records(
    self, session: AsyncSession, company: UUID, domains: DomainsFake
  ) -> None:
    domains.on("create", {"id": "rd_1"})
    domains.on("get", {"id": "rd_1", "status": "pending", "records": [RECEIVING_RECORD]})
    result = await claim_custom_domain(session, company, "HansBolag.example")
    assert result.ok is True
    assert (result.data["resend_domain_id"], result.data["status"]) == ("rd_1", "pending")
    assert domains.called("create") == [{"name": "hansbolag.example", "region": "eu-west-1", "capabilities": RECEIVING_ONLY}]
    [row] = await domain_rows(session, company)
    assert (row["domain"], row["dns_records"]) == ("hansbolag.example", [RECEIVING_RECORD])

  async def test_returns_409_when_the_company_already_has_a_domain(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, "redan.example")
    result = await claim_custom_domain(session, company, "hansbolag.example")
    assert (result.ok, result.status) == (False, 409)
    assert "redan en egen domän" in str(result.error)
    assert domains.called("create") == []

  async def test_returns_409_when_another_company_owns_the_domain_without_leaking_who(
    self, session: AsyncSession, company: UUID, user: User, domains: DomainsFake
  ) -> None:
    await insert_domain(session, await make_company(session, user, name="Annan AB", active=False), "hansbolag.example")
    result = await claim_custom_domain(session, company, "hansbolag.example")
    assert (result.ok, result.status, result.error) == (False, 409, "Domänen är redan registrerad.")

  async def test_rolls_back_the_row_when_resend_registration_fails_and_no_existing_domain_can_be_adopted(
    self, session: AsyncSession, company: UUID, domains: DomainsFake
  ) -> None:
    domains.on("create", error={"message": "quota exceeded", "statusCode": 422, "name": "validation_error"})
    domains.on("list", {"data": [], "has_more": False})
    result = await claim_custom_domain(session, company, "hansbolag.example")
    assert (result.ok, result.status) == (False, 502)
    assert "quota exceeded" in str(result.error)
    assert await domain_rows(session, company) == []

  async def test_adopts_an_orphaned_receiving_only_resend_domain_when_create_says_it_already_exists(
    self, session: AsyncSession, company: UUID, domains: DomainsFake
  ) -> None:
    domains.on("create", error={"message": "domain already exists", "statusCode": 409, "name": "validation_error"})
    domains.on("list", {"data": [{"id": "rd_9", "name": "HansBolag.example", "status": "pending", "capabilities": RECEIVING_ONLY}], "has_more": False})
    domains.on("get", {"id": "rd_9", "status": "pending", "records": [RECEIVING_RECORD]})
    result = await claim_custom_domain(session, company, "hansbolag.example")
    assert result.ok is True
    assert result.data["resend_domain_id"] == "rd_9"

  async def test_refuses_to_adopt_a_sending_domain(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    # The platform's outbound domain must never bind to a tenant.
    domains.on("create", error={"message": "domain already exists", "statusCode": 409, "name": "validation_error"})
    domains.on("list", {"data": [{"id": "rd_prod_send", "name": "hansbolag.example", "status": "verified", "capabilities": SENDING_ONLY}], "has_more": False})
    result = await claim_custom_domain(session, company, "hansbolag.example")
    assert (result.ok, result.status) == (False, 409)
    assert "underdomän" in str(result.error)
    assert domains.called("get") == []
    assert await domain_rows(session, company) == []


@pytest.mark.asyncio
class TestCheckCustomDomainVerification:
  async def test_returns_404_when_the_company_has_no_custom_domain(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    result = await check_custom_domain_verification(session, company)
    assert (result.ok, result.status) == (False, 404)

  async def test_persists_the_verified_status_from_resend(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("verify", {"object": "domain", "id": "rd_1"})
    domains.on("get", {"id": "rd_1", "status": "verified", "capabilities": RECEIVING_ONLY, "records": [{**RECEIVING_RECORD, "status": "verified"}]})
    result = await check_custom_domain_verification(session, company)
    assert result.ok is True
    assert result.data["status"] == "verified"
    assert domains.called("verify") == ["rd_1"]
    [row] = await domain_rows(session, company)
    assert (row["status"], row["verified_at"] is not None) == ("verified", True)

  async def test_never_verifies_a_domain_whose_receiving_capability_is_disabled(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_send")
    domains.on("verify", {"object": "domain", "id": "rd_send"})
    # Verified for SENDING: must not count.
    domains.on("get", {"id": "rd_send", "status": "verified", "capabilities": SENDING_ONLY, "records": []})
    result = await check_custom_domain_verification(session, company)
    assert (result.ok, result.status) == (False, 409)
    assert "mottagning" in str(result.error)
    [row] = await domain_rows(session, company)
    assert (row["status"], row["verified_at"]) == ("pending", None)


@pytest.mark.asyncio
class TestRemoveCustomDomain:
  async def test_removes_the_resend_domain_and_deletes_the_row(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("get", {"id": "rd_1", "status": "pending", "capabilities": RECEIVING_ONLY, "records": []})
    domains.on("remove", {"id": "rd_1", "deleted": True})
    result = await remove_custom_domain(session, company)
    assert result.ok is True
    assert domains.called("remove") == ["rd_1"]
    assert await domain_rows(session, company) == []

  async def test_tolerates_a_domain_already_gone_from_resend(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("get", error={"message": "not found", "statusCode": 404, "name": "not_found"})
    result = await remove_custom_domain(session, company)
    assert result.ok is True
    assert domains.called("remove") == []
    assert await domain_rows(session, company) == []

  async def test_keeps_the_row_when_resend_removal_fails(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    # A verified orphan must never become adoptable.
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("get", {"id": "rd_1", "status": "pending", "capabilities": RECEIVING_ONLY, "records": []})
    domains.on("remove", error={"message": "internal error", "statusCode": 500, "name": "application_error"})
    result = await remove_custom_domain(session, company)
    assert (result.ok, result.status) == (False, 502)
    assert len(await domain_rows(session, company)) == 1

  async def test_deletes_the_row_but_never_the_resend_domain_when_it_is_not_receiving_only(
    self, session: AsyncSession, company: UUID, domains: DomainsFake
  ) -> None:
    # A legacy row bound to the platform's outbound sending domain.
    await insert_domain(session, company, resend_domain_id="rd_prod_send")
    domains.on("get", {"id": "rd_prod_send", "status": "verified", "capabilities": SENDING_ONLY, "records": []})
    result = await remove_custom_domain(session, company)
    assert result.ok is True
    assert domains.called("remove") == []
    assert await domain_rows(session, company) == []


@pytest.mark.asyncio
class TestFindCompanyForRecipientDomains:
  async def test_returns_the_first_match_in_recipient_order_regardless_of_row_order(self, session: AsyncSession, company: UUID, user: User) -> None:
    second = await make_company(session, user, name="Andra AB", active=False)
    await insert_domain(session, second, "second.example", status="verified")
    await insert_domain(session, company, "first.example", status="verified")
    match = await find_company_for_recipient_domains(session, ["first.example", "second.example"])
    assert match == {"companyId": str(company), "domain": "first.example"}

  async def test_returns_null_when_nothing_matches(self, session: AsyncSession, company: UUID) -> None:
    await insert_domain(session, company, "known.example", status="verified")
    assert await find_company_for_recipient_domains(session, ["unknown.example"]) is None

  async def test_returns_null_without_querying_when_there_are_no_recipient_domains(self, session: AsyncSession) -> None:
    assert await find_company_for_recipient_domains(session, []) is None


@pytest.mark.asyncio
class TestApplyDomainStatusFromWebhook:
  async def test_updates_the_matching_row_and_reports_true_when_receiving_is_confirmed(
    self, session: AsyncSession, company: UUID, domains: DomainsFake
  ) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("get", {"id": "rd_1", "status": "verified", "capabilities": RECEIVING_ONLY, "records": [RECEIVING_RECORD]})
    assert await apply_domain_status_from_webhook(session, {"id": "rd_1", "status": "verified", "records": []}) is True
    assert domains.called("get") == ["rd_1"]
    [row] = await domain_rows(session, company)
    assert (row["status"], row["verified_at"] is not None, row["dns_records"]) == ("verified", True, [])

  async def test_never_flips_a_sending_only_domain_to_verified_off_the_event_status(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("get", {"id": "rd_1", "status": "verified", "capabilities": SENDING_ONLY, "records": []})
    # The row matched, but the verified transition was refused: only last_checked_at moved.
    assert await apply_domain_status_from_webhook(session, {"id": "rd_1", "status": "verified", "records": []}) is True
    assert domains.called("get") == ["rd_1"]
    [row] = await domain_rows(session, company)
    assert (row["status"], row["verified_at"], row["last_checked_at"] is not None) == ("pending", None, True)

  async def test_keeps_stored_status_when_the_capability_lookup_fails(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    domains.on("get", error={"message": "boom"})
    assert await apply_domain_status_from_webhook(session, {"id": "rd_1", "status": "verified"}) is True
    [row] = await domain_rows(session, company)
    assert row["status"] == "pending"

  async def test_skips_the_capability_lookup_for_non_verified_statuses(self, session: AsyncSession, company: UUID, domains: DomainsFake) -> None:
    await insert_domain(session, company, resend_domain_id="rd_1")
    assert await apply_domain_status_from_webhook(session, {"id": "rd_1", "status": "failed"}) is True
    assert domains.calls == []
    [row] = await domain_rows(session, company)
    assert row["status"] == "failed"

  async def test_reports_false_for_unknown_resend_domain_ids(self, session: AsyncSession, domains: DomainsFake) -> None:
    assert await apply_domain_status_from_webhook(session, {"id": "rd_unknown", "status": "verified"}) is False
    assert domains.calls == []
