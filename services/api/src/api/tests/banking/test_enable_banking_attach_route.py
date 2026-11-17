"""Port of src/extensions/general/enable-banking/__tests__/attach-route.test.ts (9 cases, 17 rows): POST
/extensions/ext/enable-banking/attach, the checked shared-session attachment.

As in the TS, the service-only attach_shared_bank_session RPC (api.auth.bank_session_attach) is replaced, and the
capability gate and the rate limiter are replaced (allowed unless a case says otherwise). "Never reads tables
directly" is that no bank_connections row appears outside the RPC.
"""

from typing import Any
from uuid import UUID

import pytest
from api.auth import bank_session_attach
from api.auth.bank_session_attach import BankSessionAttachError
from api.auth.rate_limit_http import RateLimitResult
from api.models.user import User
from api.tests.banking.enable_banking_harness import Gates, body_of, make_ctx, make_request, route, without_company, without_user
from api.tests.banking.enable_banking_harness import gates as gates  # noqa: F401 - the fixture
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import Response

pytestmark = pytest.mark.asyncio

SOURCE_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
RECEIPT = {"connection_id": "new-connection", "account_count": 2, "bank_name": "Test bank", "consent_expires": "2027-01-01T00:00:00Z"}


class Rpc:
  def __init__(self, monkeypatch: pytest.MonkeyPatch, steps: list[str]) -> None:
    self.calls: list[tuple[Any, ...]] = []
    self.result: Any = dict(RECEIPT)
    self.error: Exception | None = None

    async def attach(_session: AsyncSession, company_id: UUID, user_id: UUID | None, source_connection_id: UUID) -> Any:
      self.calls.append((str(company_id), str(user_id), str(source_connection_id)))
      steps.append("commit")
      if self.error is not None:
        raise self.error
      return self.result

    monkeypatch.setattr(bank_session_attach, "attach_shared_bank_session", attach)


@pytest.fixture
def steps() -> list[str]:
  return []


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch, steps: list[str]) -> Rpc:
  return Rpc(monkeypatch, steps)


async def _connections(session: AsyncSession, company: UUID) -> int:
  return (await session.execute(text("SELECT count(*) FROM bank_connections WHERE company_id = :c"), {"c": company})).scalar_one()


def _request(body: Any = None) -> Any:
  return make_request("POST", "/attach", {"connection_id": SOURCE_ID} if body is None else body)


ATTACH = route("POST", "/attach")


class TestCheckedSharedSessionAttachmentRoute:
  async def test_inserts_through_one_actor_scoped_transaction_and_emits_only_after_its_receipt(
    self, gates: Gates, rpc: Rpc, steps: list[str], session: AsyncSession, company: UUID, user: User
  ) -> None:
    ctx, _, emit = make_ctx(session, company, user.id, steps=steps)
    response = await ATTACH(_request(), ctx)
    assert response.status_code == 200
    assert body_of(response) == {"connection_id": "new-connection", "account_count": 2}
    assert rpc.calls == [(str(company), str(user.id), SOURCE_ID)]
    assert await _connections(session, company) == 0
    assert steps == ["commit", "emit"]
    assert emit.wire() == [
      {
        "type": "bank_connection.consent_granted",
        "payload": {
          "connectionId": RECEIPT["connection_id"],
          "bankName": RECEIPT["bank_name"],
          "accountCount": 2,
          "consentExpiresAt": RECEIPT["consent_expires"],
          "userId": str(user.id),
          "companyId": str(company),
        },
      }
    ]

  @pytest.mark.parametrize(("code", "status"), [("P0002", 404), ("PT409", 409), ("42501", 403), ("XX000", 500)])
  async def test_maps_refusal_without_success_events(
    self, code: str, status: int, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User
  ) -> None:
    rpc.error = BankSessionAttachError("Attachment refused", code)
    ctx, _, emit = make_ctx(session, company, user.id)
    assert (await ATTACH(_request(), ctx)).status_code == status
    assert emit.events == []

  async def test_returns_401_before_any_business_read_when_anonymous(self, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await ATTACH(_request(), without_user(ctx))).status_code == 401
    assert gates.capability_calls == []
    assert rpc.calls == []

  async def test_requires_company_context(self, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await ATTACH(_request(), without_company(ctx))).status_code == 400
    assert rpc.calls == []

  @pytest.mark.parametrize("body", [{}, None, {"connection_id": 1}, {"connection_id": "invalid"}], ids=["empty", "null", "number", "invalid"])
  async def test_rejects_invalid_input(self, body: Any, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    request = make_request("POST", "/attach", raw=b"null") if body is None else _request(body)
    assert (await ATTACH(request, ctx)).status_code == 400
    assert rpc.calls == []

  async def test_rejects_malformed_json(self, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User) -> None:
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await ATTACH(make_request("POST", "/attach", raw=b"{"), ctx)).status_code == 400
    assert rpc.calls == []

  @pytest.mark.parametrize("gate", ["capability", "rate-limit"])
  async def test_honors_the_gate_before_attachment(self, gate: str, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User) -> None:
    if gate == "capability":
      gates.capability = Response(None, status_code=403)
    else:
      gates.rate_limit = RateLimitResult(ok=False, response=Response(None, status_code=429))  # type: ignore[arg-type]
    ctx, _, _ = make_ctx(session, company, user.id)
    assert (await ATTACH(_request(), ctx)).status_code == (403 if gate == "capability" else 429)
    assert rpc.calls == []

  async def test_rejects_a_missing_receipt_without_emitting_success(self, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User) -> None:
    rpc.result = None
    ctx, _, emit = make_ctx(session, company, user.id)
    assert (await ATTACH(_request(), ctx)).status_code == 500
    assert emit.events == []

  async def test_keeps_committed_attachment_successful_when_the_audit_handler_fails(
    self, gates: Gates, rpc: Rpc, session: AsyncSession, company: UUID, user: User
  ) -> None:
    ctx, log, emit = make_ctx(session, company, user.id)
    emit.error = RuntimeError("Audit unavailable")
    assert (await ATTACH(_request(), ctx)).status_code == 200
    assert log.calls["error"]
