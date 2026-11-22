"""Port of custom-domain-routes.test.ts (src/extensions/general/invoice-inbox/__tests__, 13 cases), plus Python-only
cases for GET /inbox/address and POST /inbox/rotate over the ported rotate_company_inbox RPC.

The TS mocked the custom-domains lib (claim, verify, remove, get) and the inbox quota; the same seams are monkeypatched
here. The caller's role is the test user's real membership row, the sandbox flag the real company_settings column.
"""

from typing import Any
from uuid import UUID

import pytest
from api.models.user import User
from api.settings import settings
from api.supplier_invoices import custom_domains
from api.supplier_invoices.custom_domains import CustomDomainResult
from api.tests.fixtures.pg import as_user
from api.tests.purchasing.conftest import set_role
from api.tests.purchasing.inbox_harness import Quota, body_of, make_ctx, make_request, quota, route
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

__all__ = ["quota"]

DOMAIN_ROW = {
  "id": "row-1",
  "company_id": "company-1",
  "domain": "hansbolag.example",
  "status": "pending",
  "resend_domain_id": "rd_1",
  "dns_records": [],
  "verified_at": None,
  "last_checked_at": None,
}


class Domains:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.calls: dict[str, list[tuple[Any, ...]]] = {"claim": [], "verify": [], "remove": [], "get": []}
    self.claim = CustomDomainResult(ok=True, data=DOMAIN_ROW)
    self.verify = CustomDomainResult(ok=True, data=DOMAIN_ROW)
    self.remove = CustomDomainResult(ok=True, data={"removed": True})
    self.get: Any = DOMAIN_ROW

    async def claim(_s: Any, company_id: Any, domain: str) -> CustomDomainResult:
      self.calls["claim"].append((company_id, domain))
      return self.claim

    async def verify(_s: Any, company_id: Any) -> CustomDomainResult:
      self.calls["verify"].append((company_id,))
      return self.verify

    async def remove(_s: Any, company_id: Any) -> CustomDomainResult:
      self.calls["remove"].append((company_id,))
      return self.remove

    async def get(_s: Any, company_id: Any) -> Any:
      self.calls["get"].append((company_id,))
      return self.get

    monkeypatch.setattr(custom_domains, "claim_custom_domain", claim)
    monkeypatch.setattr(custom_domains, "check_custom_domain_verification", verify)
    monkeypatch.setattr(custom_domains, "remove_custom_domain", remove)
    monkeypatch.setattr(custom_domains, "get_custom_domain", get)
    monkeypatch.setattr(settings, "INBOX_CUSTOM_DOMAINS_ENABLED", "true")


@pytest.fixture
def domains(monkeypatch: pytest.MonkeyPatch, quota: Quota) -> Domains:
  return Domains(monkeypatch)


async def call(session: AsyncSession, company: UUID, user: User, method: str, path: str, body: Any = None) -> Any:
  ctx, _, _ = make_ctx(session, company, user.id)
  return await route(method, path)(make_request(method, path, body), ctx)


class TestGetDomain:
  async def test_returns_401_without_context(self) -> None:
    assert (await route("GET", "/inbox/domain")(make_request("GET", "/inbox/domain"), None)).status_code == 401

  async def test_returns_the_current_domain_row_or_null(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    response = await call(session, company, user, "GET", "/inbox/domain")
    assert response.status_code == 200
    assert body_of(response)["data"]["domain"] == "hansbolag.example"
    assert domains.calls["get"] == [(str(company),)]


class TestClaimDomain:
  async def test_returns_403_for_non_admin_members(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    await set_role(session, company, user.id, "member")
    assert (await call(session, company, user, "POST", "/inbox/domain", {"domain": "hansbolag.example"})).status_code == 403
    assert domains.calls["claim"] == []

  async def test_claims_the_domain_for_admins(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    await set_role(session, company, user.id, "admin")
    response = await call(session, company, user, "POST", "/inbox/domain", {"domain": "hansbolag.example"})
    assert response.status_code == 200
    assert body_of(response)["data"]["id"] == "row-1"
    assert domains.calls["claim"] == [(str(company), "hansbolag.example")]

  async def test_maps_lib_failures_to_their_status_codes(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    domains.claim = CustomDomainResult(ok=False, status=409, error="Domänen är redan registrerad.")
    response = await call(session, company, user, "POST", "/inbox/domain", {"domain": "hansbolag.example"})
    assert response.status_code == 409
    assert body_of(response) == {"error": "Domänen är redan registrerad."}

  async def test_rejects_a_missing_domain_field_with_400(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    assert (await call(session, company, user, "POST", "/inbox/domain", {})).status_code == 400
    assert domains.calls["claim"] == []

  async def test_blocks_sandbox_companies_from_claiming_a_domain(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    await session.execute(
      text("""
        INSERT INTO company_settings (company_id, user_id, is_sandbox) VALUES (:c, :u, true)
        ON CONFLICT (company_id) DO UPDATE SET is_sandbox = true
      """),
      {"c": company, "u": user.id},
    )
    response = await call(session, company, user, "POST", "/inbox/domain", {"domain": "hansbolag.example"})
    assert response.status_code == 403
    assert domains.calls["claim"] == []


class TestVerifyDomain:
  async def test_returns_403_for_viewers(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    await set_role(session, company, user.id, "viewer")
    assert (await call(session, company, user, "POST", "/inbox/domain/verify")).status_code == 403

  async def test_re_checks_verification_for_admins(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    await set_role(session, company, user.id, "admin")
    domains.verify = CustomDomainResult(ok=True, data={**DOMAIN_ROW, "status": "verified"})
    response = await call(session, company, user, "POST", "/inbox/domain/verify")
    assert response.status_code == 200
    assert body_of(response)["data"]["status"] == "verified"


class TestRemoveDomain:
  async def test_returns_403_for_non_admin_members(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    await set_role(session, company, user.id, "member")
    assert (await call(session, company, user, "DELETE", "/inbox/domain")).status_code == 403
    assert domains.calls["remove"] == []

  async def test_removes_the_domain_for_owners(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    response = await call(session, company, user, "DELETE", "/inbox/domain")
    assert response.status_code == 200
    assert body_of(response)["data"]["removed"] is True

  async def test_surfaces_a_resend_removal_failure_without_deleting_the_row(self, session: AsyncSession, company: UUID, user: User, domains: Domains) -> None:
    domains.remove = CustomDomainResult(ok=False, status=502, error="Kunde inte ta bort domänen.")
    assert (await call(session, company, user, "DELETE", "/inbox/domain")).status_code == 502


class TestCustomDomainsGate:
  async def test_returns_403_feature_disabled_on_every_inbox_domain_route_when_the_flag_is_off(
    self, session: AsyncSession, company: UUID, user: User, domains: Domains, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "INBOX_CUSTOM_DOMAINS_ENABLED", "")
    for method, path in (("GET", "/inbox/domain"), ("POST", "/inbox/domain"), ("POST", "/inbox/domain/verify"), ("DELETE", "/inbox/domain")):
      response = await call(session, company, user, method, path)
      assert response.status_code == 403
      assert body_of(response)["code"] == "FEATURE_DISABLED"
    assert all(calls == [] for calls in domains.calls.values())


class TestInboxAddress:
  """Python-only: the shared address and its rotation over the ported RPC."""

  async def test_answers_503_without_an_inbound_domain(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "")
    assert (await call(session, company, user, "GET", "/inbox/address")).status_code == 503
    assert (await call(session, company, user, "POST", "/inbox/rotate")).status_code == 503

  async def test_returns_the_active_address_and_rotates_it_for_an_owner(
    self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.fortknox.example")
    before = body_of(await call(session, company, user, "GET", "/inbox/address"))["data"]
    assert before["address"] == f"{before['local_part']}@inbox.fortknox.example"
    assert before["status"] == "active"

    async with as_user(session, user.id, company):
      rotated = await call(session, company, user, "POST", "/inbox/rotate")
    assert rotated.status_code == 200
    after = body_of(rotated)["data"]
    assert after["local_part"] != before["local_part"]
    assert after["address"] == f"{after['local_part']}@inbox.fortknox.example"
    statuses = dict((await session.execute(text("SELECT local_part, status FROM company_inboxes WHERE company_id = :c"), {"c": company})).all())
    assert statuses == {before["local_part"]: "deprecated", after["local_part"]: "active"}

  async def test_refuses_the_rotation_for_a_member(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "MAIL_INBOUND_DOMAIN", "inbox.fortknox.example")
    await set_role(session, company, user.id, "member")
    response = await call(session, company, user, "POST", "/inbox/rotate")
    assert (response.status_code, body_of(response)) == (403, {"error": "Behörighet saknas."})
