"""Port of src/extensions/general/arcim-migration/lib/__tests__/invoice-completion-routes.test.ts: the recovery API of a
blocked invoice-row pass, against the real queue."""

from typing import Any
from uuid import UUID, uuid4

import pytest
from api.common.structured_errors import get_error_entry
from api.invoices import completion_work
from api.migration_providers.invoice_completion_routes import invoice_completion_routes, retry, status
from api.models.user import User
from api.parties.rpc import RpcError
from api.tests.import_export.arcim import Fakes, context, insert_bare_invoice, insert_consent, json_of, make_request
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio


async def ask(session: AsyncSession, user: User, company: UUID, body: Any) -> Response:
  return await retry(make_request("https://example.test/retry", method="POST", body=body), context(session, user_id=user.id, company_id=company))


async def blocked(session: AsyncSession, user: User, company: UUID, *, status: int = 1, provider: str = "fortnox") -> tuple[str, str]:
  """A consent and its company's work, blocked on the consent's credentials: `(consent id, block id)`."""
  consent = await insert_consent(session, company, provider=provider, status=status, org_number="556016-0680")
  revision, block = uuid4(), uuid4()
  await session.execute(
    text("INSERT INTO provider_consent_tokens (consent_id, provider, access_token, credential_revision) VALUES (:c, :p, 'sealed', :r)"),
    {"c": consent, "p": provider, "r": revision},
  )
  await session.execute(
    text(
      """INSERT INTO invoice_completion_work
           (company_id, user_id, consent_id, provider, account_key, next_page, block_reason, blocked_revision, blocked_at, block_id)
         VALUES (:c, :u, :consent, :p, '5560160680', 1, 'PROVIDER_LICENSE_MISSING', :r, now(), :b)"""
    ),
    {"c": company, "u": user.id, "consent": consent, "p": provider, "r": revision, "b": block},
  )
  return consent, str(block)


async def block_reason(session: AsyncSession, company: UUID) -> str | None:
  return (await session.execute(text("SELECT block_reason FROM invoice_completion_work WHERE company_id = :c"), {"c": company})).scalar_one()


class TestRetry:
  @pytest.mark.parametrize("extra", [{}, {"blockId": "invalid"}, {"blockId": str(uuid4()), "companyId": "foreign"}])
  async def test_rejects_invalid_or_extended_input(self, session: AsyncSession, user: User, company: UUID, extra: dict[str, str]) -> None:
    assert (await ask(session, user, company, {"consentId": str(uuid4()), **extra})).status_code == 400

  async def test_is_404_for_a_consent_that_is_not_the_companys_live_fortnox_one(self, session: AsyncSession, user: User, company: UUID) -> None:
    other = await make_company(session, user, active=False)
    foreign, block = await blocked(session, user, other)
    revoked = await insert_consent(session, company, status=3)
    visma = await insert_consent(session, company, provider="visma")
    for consent in (foreign, revoked, visma):
      assert (await ask(session, user, company, {"consentId": consent, "blockId": block})).status_code == 404
    assert await block_reason(session, other) == "PROVIDER_LICENSE_MISSING"

  @pytest.mark.parametrize("role", ["viewer", None])
  async def test_rejects_a_caller_without_write_access(self, session: AsyncSession, user: User, company: UUID, role: str | None) -> None:
    consent, block = await blocked(session, user, company)
    if role:
      await session.execute(text("UPDATE company_members SET role = :r WHERE company_id = :c"), {"r": role, "c": company})
    else:
      await session.execute(text("DELETE FROM company_members WHERE company_id = :c"), {"c": company})
    assert (await ask(session, user, company, {"consentId": consent, "blockId": block})).status_code == 403
    assert await block_reason(session, company) == "PROVIDER_LICENSE_MISSING"

  async def test_queues_only_the_saved_completion_work(self, session: AsyncSession, user: User, company: UUID) -> None:
    consent, block = await blocked(session, user, company)
    response = await ask(session, user, company, {"consentId": consent, "blockId": block})
    assert (response.status_code, json_of(response)) == (202, {"data": {"queued": True}})
    assert await block_reason(session, company) is None

  async def test_does_not_report_a_stale_retry_as_queued(self, session: AsyncSession, user: User, company: UUID) -> None:
    consent, _block = await blocked(session, user, company)
    response = await ask(session, user, company, {"consentId": consent, "blockId": str(uuid4())})
    assert (response.status_code, json_of(response)["error"]["code"]) == (409, "INVOICE_COMPLETION_409")
    assert await block_reason(session, company) == "PROVIDER_LICENSE_MISSING"

  async def test_names_an_expired_connection_and_hides_any_other_refusal(
    self, session: AsyncSession, user: User, company: UUID, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    consent, block = await blocked(session, user, company)
    queue = Fakes(monkeypatch).patch(completion_work, "retry_invoice_completion_work")
    queue.once = [RpcError("PROVIDER_AUTH_EXPIRED"), RpcError("private detail")]
    expired, failed = [await ask(session, user, company, {"consentId": consent, "blockId": block}) for _ in range(2)]
    entry = get_error_entry("PROVIDER_AUTH_EXPIRED")
    assert entry is not None
    assert (json_of(expired)["error"]["code"], json_of(expired)["error"]["message"]) == ("PROVIDER_AUTH_EXPIRED", entry.message_sv)
    assert (failed.status_code, json_of(failed)["error"]["code"]) == (500, "INVOICE_COMPLETION_500")
    assert "private" not in str(json_of(failed))


class TestStatus:
  async def test_returns_the_persisted_block_without_caching_it(self, session: AsyncSession, user: User, company: UUID) -> None:
    consent, block = await blocked(session, user, company)
    await insert_bare_invoice(session, company, user.id, "1")
    response = await status(make_request("https://example.test/status"), context(session, user_id=user.id, company_id=company))
    assert (response.status_code, response.headers["cache-control"]) == (200, "no-store")
    data = json_of(response)["data"]
    assert (data["consentId"], data["blockId"], data["reason"]) == (consent, block, "PROVIDER_LICENSE_MISSING")

  async def test_is_null_for_a_company_with_nothing_blocked(self, session: AsyncSession, user: User, company: UUID) -> None:
    await blocked(session, user, await make_company(session, user, active=False))
    response = await status(make_request("https://example.test/status"), context(session, user_id=user.id, company_id=company))
    assert json_of(response) == {"data": None}


async def test_the_routes_are_registered() -> None:
  assert [(route.method, route.path) for route in invoice_completion_routes] == [("GET", "/invoice-completion"), ("POST", "/invoice-completion/retry")]
