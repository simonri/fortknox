"""Accounted's src/lib/auth/__tests__/oauth-flows.test.ts against api.auth.oauth_flows / oauth_flow_crypto.

The TS ran the functions against a chainable Supabase mock and asserted the recorded filters. Here they run against
real Postgres: each "the whole check is in the predicate" case seeds the rows the predicate must refuse (consumed,
expired, other kind, other origin, already handed off) next to the live one. tenancy's resolve_brand_by_host is a
double, as the TS mocked resolveBrandByHost; NEXT_PUBLIC_APP_URL is FORTKNOX_FRONTEND_BASE_URL and
SUPABASE_SERVICE_ROLE_KEY is FORTKNOX_CREDENTIALS_ENCRYPTION_KEY.
"""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from api.auth.oauth_flow_crypto import OAuthFlowCryptoError, decrypt_oauth_flow_value, encrypt_oauth_flow_value
from api.auth.oauth_flows import (
  OAuthFlow,
  OAuthFlowHandoff,
  OAuthFlowIdentity,
  OAuthFlowStateInspection,
  UsedOAuthFlow,
  consume_oauth_flow_handoff,
  consume_oauth_flow_state,
  create_oauth_flow,
  inspect_oauth_flow_handoff,
  inspect_oauth_flow_state,
  mint_oauth_flow_handoff,
  new_oauth_flow_id,
  peek_oauth_flow_handoff,
  peek_oauth_flow_state,
  purge_expired_oauth_flows,
  request_host,
  request_matches_origin,
  resolve_oauth_origin,
)
from api.companies import service as companies_service
from api.settings import settings
from api.tests.auth.fake_requests import make_request
from api.tests.fixtures.pg import insert_company, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

ORIGIN = "https://brand.example"


def ctx(*parts: str) -> str:
  return json.dumps(list(parts), separators=(",", ":"))


class BrandDouble:
  def __init__(self) -> None:
    self.result: Any = None
    self.calls: list[str] = []

  async def __call__(self, host: str) -> Any:
    self.calls.append(host)
    return self.result


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> BrandDouble:
  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-service-role-secret")
  monkeypatch.setattr(settings, "FRONTEND_BASE_URL", "https://app.example")
  brand = BrandDouble()
  monkeypatch.setattr(companies_service, "resolve_brand_by_host", brand)
  return brand


async def seeded(session: AsyncSession) -> tuple[str, str]:
  user_id = await insert_user(session)
  company_id = await insert_company(session, user_id)
  return str(user_id), str(company_id)


async def flow_for(session: AsyncSession, state: str = "state-1", **overrides: Any) -> OAuthFlow:
  user_id, company_id = await seeded(session)
  values: dict[str, Any] = {
    "id": state,
    "kind": "skatteverket",
    "company_id": company_id,
    "user_id": user_id,
    "origin": ORIGIN,
    "redirect_uri": "https://oauth.example/cb",
    "code_verifier": "verifier-1",
    "connector_state": None,
    "return_to": "/settings/tax",
  }
  values.update(overrides)
  await create_oauth_flow(session, **values)
  values.pop("ttl_seconds", None)
  return OAuthFlow(**values)


async def column(session: AsyncSession, state: str, name: str) -> Any:
  return (await session.execute(text(f"SELECT {name} FROM oauth_flows WHERE id = :id"), {"id": state})).scalar_one_or_none()


class TestOAuthFlowCrypto:
  async def test_round_trips_under_the_same_context_and_refuses_another(self) -> None:
    ct = encrypt_oauth_flow_value("secret", "ctx-a")
    assert ct.startswith("v1:")
    assert "secret" not in ct
    assert decrypt_oauth_flow_value(ct, "ctx-a") == "secret"
    with pytest.raises(OAuthFlowCryptoError):
      decrypt_oauth_flow_value(ct, "ctx-b")

  async def test_never_accepts_a_plaintext_value_as_a_decryption(self) -> None:
    with pytest.raises(OAuthFlowCryptoError, match="ciphertext"):
      decrypt_oauth_flow_value("secret", "ctx")


class TestRequestHost:
  async def test_prefers_the_host_header_over_the_reconstructed_url_and_normalises_it(self) -> None:
    assert request_host(make_request("https://internal.example/cb", {"host": "Brand.Example."})) == "brand.example"

  async def test_falls_back_to_the_url_host_for_a_malformed_host_header(self) -> None:
    assert request_host(make_request("https://app.example/cb", {"host": "evil.example/path"})) == "app.example"

  async def test_matches_an_origin_by_host_regardless_of_the_scheme_the_proxy_reported(self) -> None:
    req = make_request("http://app.example/cb")
    assert request_matches_origin(req, "https://app.example") is True
    assert request_matches_origin(req, "https://oauth.example") is False


class TestResolveOAuthOrigin:
  async def test_returns_the_app_origin_for_the_app_host_without_a_brand_lookup(self, env: BrandDouble) -> None:
    assert await resolve_oauth_origin(make_request("https://app.example/x")) == "https://app.example"
    assert await resolve_oauth_origin(make_request("http://app.example/x")) == "https://app.example"
    assert await resolve_oauth_origin(make_request("http://APP.example./x")) == "https://app.example"
    assert env.calls == []

  async def test_treats_an_internal_proxy_upstream_host_as_the_app_origin(self, env: BrandDouble) -> None:
    assert await resolve_oauth_origin(make_request("http://127.0.0.1:3000/x")) == "https://app.example"
    assert env.calls == []

  async def test_returns_a_brand_origin_only_when_the_brands_table_resolves_the_exact_host(self, env: BrandDouble) -> None:
    env.result = SimpleNamespace(domain="brand.example")
    assert await resolve_oauth_origin(make_request("https://brand.example/x")) == "https://brand.example"
    env.result = SimpleNamespace(domain="other.example")
    assert await resolve_oauth_origin(make_request("https://brand.example/x")) == "https://app.example"
    env.result = None
    assert await resolve_oauth_origin(make_request("https://stranger.example/x")) == "https://app.example"

  async def test_always_answers_a_known_brand_as_https_and_never_a_non_default_port(self, env: BrandDouble) -> None:
    env.result = SimpleNamespace(domain="brand.example")
    assert await resolve_oauth_origin(make_request("http://brand.example/x")) == "https://brand.example"
    assert await resolve_oauth_origin(make_request("https://brand.example:8443/x")) == "https://app.example"


class TestCreateOAuthFlow:
  async def test_stores_the_verifier_encrypted_and_bound_to_the_row_identity(self, session: AsyncSession) -> None:
    flow = await flow_for(session, connector_state="cs")
    row = (await session.execute(text("SELECT * FROM oauth_flows WHERE id = 'state-1'"))).mappings().one()
    assert (row["id"], row["kind"], str(row["company_id"]), str(row["user_id"]), row["origin"], row["redirect_uri"]) == (
      "state-1",
      "skatteverket",
      flow.company_id,
      flow.user_id,
      ORIGIN,
      "https://oauth.example/cb",
    )
    assert (row["connector_state"], row["return_to"]) == ("cs", "/settings/tax")
    assert "verifier-1" not in row["code_verifier"]
    assert decrypt_oauth_flow_value(row["code_verifier"], ctx("state-1", flow.user_id, ORIGIN, "code_verifier")) == "verifier-1"
    ttl = row["expires_at"] - datetime.now(UTC)
    assert timedelta(minutes=9) < ttl <= timedelta(minutes=10)

  async def test_throws_when_the_insert_fails(self, session: AsyncSession) -> None:
    # An unknown company breaks the foreign key, as the TS mock's insert error did.
    user_id, _ = await seeded(session)
    with pytest.raises(RuntimeError, match="Failed to create OAuth flow"):
      await create_oauth_flow(
        session,
        id="s",
        kind="skatteverket",
        company_id="99999999-9999-4999-8999-999999999999",
        user_id=user_id,
        origin="https://app.example",
        redirect_uri="https://app.example/cb",
      )

  async def test_mints_unguessable_ids(self) -> None:
    a = new_oauth_flow_id()
    assert len(a) == 43
    assert new_oauth_flow_id() != a


class TestConsumeOAuthFlowState:
  async def test_consumes_with_the_whole_check_in_the_predicate_and_returns_the_decrypted_flow(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    assert await consume_oauth_flow_state(session, "state-1", "other-kind") is None  # type: ignore[arg-type]
    assert await consume_oauth_flow_state(session, "state-1", "skatteverket") == flow
    assert await column(session, "state-1", "used_at") is not None
    # Consumed: a replay gets nothing.
    assert await consume_oauth_flow_state(session, "state-1", "skatteverket") is None
    # Expired: nothing either.
    await flow_for(session, "state-2", ttl_seconds=-1)
    assert await consume_oauth_flow_state(session, "state-2", "skatteverket") is None

  async def test_returns_null_for_no_row_a_query_error_and_an_unreadable_verifier(self, session: AsyncSession) -> None:
    assert await consume_oauth_flow_state(session, "s", "skatteverket") is None
    await flow_for(session)
    await session.execute(text("UPDATE oauth_flows SET code_verifier = 'v1:not-really' WHERE id = 'state-1'"))
    assert await consume_oauth_flow_state(session, "state-1", "skatteverket") is None

    class Broken:
      async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("x")

    assert await consume_oauth_flow_state(Broken(), "s", "skatteverket") is None  # type: ignore[arg-type]


class TestHandoff:
  async def test_stashes_the_provider_code_encrypted_under_a_fresh_handoff_id_only_onto_a_consumed_row(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    # An unconsumed row is refused.
    with pytest.raises(RuntimeError, match="handed off"):
      await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    assert handoff_id != flow.id
    row = (await session.execute(text("SELECT * FROM oauth_flows WHERE id = 'state-1'"))).mappings().one()
    assert row["handoff_id"] == handoff_id
    assert row["handoff_error"] is None
    assert "code-1" not in row["handoff_code"]
    assert decrypt_oauth_flow_value(row["handoff_code"], ctx("state-1", handoff_id, flow.user_id, ORIGIN, "handoff_code")) == "code-1"
    ttl = row["handoff_expires_at"] - datetime.now(UTC)
    assert timedelta(minutes=4) < ttl <= timedelta(minutes=5)

  async def test_throws_when_the_row_was_already_handed_off(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    with pytest.raises(RuntimeError, match="handed off"):
      await mint_oauth_flow_handoff(session, flow, provider_error="nej")

  async def test_claims_the_handoff_bound_to_the_origin_and_returns_the_decrypted_result(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    assert await consume_oauth_flow_handoff(session, handoff_id, "https://other.example", "skatteverket") is None
    result = await consume_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket")
    expected = {f: getattr(flow, f) for f in OAuthFlow.__dataclass_fields__}
    assert result == OAuthFlowHandoff(**expected, provider_code="code-1", provider_error=None)
    # DELETE RETURNING: the code left the database with the read; only the spent row came back.
    assert await column(session, "state-1", "handoff_code") is None

  async def test_returns_null_for_a_missing_row_and_for_a_tampered_payload(self, session: AsyncSession) -> None:
    assert await consume_oauth_flow_handoff(session, "h", ORIGIN, "skatteverket") is None
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    await session.execute(text("UPDATE oauth_flows SET handoff_code = 'v1:garbage' WHERE id = 'state-1'"))
    assert await consume_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket") is None

  async def test_puts_the_claimed_row_back_spent_identity_and_times_only_no_secret_no_handoff(self, session: AsyncSession) -> None:
    flow = await flow_for(session, connector_state="signed-cs")
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    before = (await session.execute(text("SELECT created_at, expires_at, used_at FROM oauth_flows WHERE id = 'state-1'"))).one()
    result = await consume_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket")
    assert result is not None and result.provider_code == "code-1"
    row = (await session.execute(text("SELECT * FROM oauth_flows WHERE id = 'state-1'"))).mappings().one()
    # Exactly these columns: no verifier, connector state or provider result, and no handoff, so no consume can
    # match the row again.
    assert {k: v for k, v in row.items() if v is not None} == {
      "id": "state-1",
      "kind": "skatteverket",
      "company_id": UUID(flow.company_id),
      "user_id": UUID(flow.user_id),
      "origin": ORIGIN,
      "redirect_uri": "https://oauth.example/cb",
      "return_to": "/settings/tax",
      "created_at": before.created_at,
      "expires_at": before.expires_at,
      "used_at": before.used_at,
    }
    assert await consume_oauth_flow_state(session, "state-1", "skatteverket") is None
    assert await consume_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket") is None

  async def test_still_answers_the_claim_when_the_spent_row_cannot_be_put_back(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    real = session.execute
    tried: list[str] = []

    async def execute(statement: Any, *args: Any, **kwargs: Any) -> Any:
      if str(statement).strip().startswith("INSERT INTO oauth_flows"):
        tried.append("insert")
        raise RuntimeError("insert refused")
      return await real(statement, *args, **kwargs)

    monkeypatch.setattr(session, "execute", execute)
    result = await consume_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket")
    assert result is not None and result.provider_code == "code-1" and tried == ["insert"]


class TestInspect:
  async def test_reads_the_row_with_no_liveness_filter_and_without_writing(self, session: AsyncSession) -> None:
    await flow_for(session)
    before = (await session.execute(text("SELECT * FROM oauth_flows WHERE id = 'state-1'"))).mappings().one()
    assert (await inspect_oauth_flow_state(session, "state-1", "skatteverket")).status == "live"
    assert (await inspect_oauth_flow_state(session, "state-1", "other")).status == "unknown"  # type: ignore[arg-type]
    assert (await session.execute(text("SELECT * FROM oauth_flows WHERE id = 'state-1'"))).mappings().one() == before

  async def test_names_a_consumed_unexpired_state_with_whose_flow_it_was_and_when(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    times = (await session.execute(text("SELECT created_at, used_at FROM oauth_flows WHERE id = 'state-1'"))).one()
    assert await inspect_oauth_flow_state(session, "state-1", "skatteverket") == OAuthFlowStateInspection(
      "used",
      UsedOAuthFlow(
        user_id=flow.user_id,
        company_id=flow.company_id,
        origin=ORIGIN,
        id="state-1",
        return_to="/settings/tax",
        started_at=int(times.created_at.timestamp() * 1000),
        used_at=int(times.used_at.timestamp() * 1000),
      ),
    )

  async def test_tells_unknown_expired_used_or_not_live_and_a_failed_read_apart(self, session: AsyncSession) -> None:
    assert await inspect_oauth_flow_state(session, "nope", "skatteverket") == OAuthFlowStateInspection("unknown")
    await flow_for(session, "expired", ttl_seconds=-60)
    assert await inspect_oauth_flow_state(session, "expired", "skatteverket") == OAuthFlowStateInspection("expired")
    await flow_for(session, "expired-used", ttl_seconds=-60)
    await session.execute(text("UPDATE oauth_flows SET used_at = now() - interval '1 minute' WHERE id = 'expired-used'"))
    assert await inspect_oauth_flow_state(session, "expired-used", "skatteverket") == OAuthFlowStateInspection("expired")
    await flow_for(session, "live")
    assert await inspect_oauth_flow_state(session, "live", "skatteverket") == OAuthFlowStateInspection("live")

    class Broken:
      def begin_nested(self) -> Any:
        raise RuntimeError("x")

    assert await inspect_oauth_flow_state(Broken(), "live", "skatteverket") == OAuthFlowStateInspection("lookup_failed")  # type: ignore[arg-type]

  async def test_names_why_a_handoff_was_refused_by_its_id_alone(self, session: AsyncSession) -> None:
    assert await inspect_oauth_flow_handoff(session, "handoff-1", ORIGIN, "skatteverket") == "handoff_unknown"
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    assert await inspect_oauth_flow_handoff(session, handoff_id, "https://app.example", "skatteverket") == "handoff_wrong_origin"
    # Live and on this origin: the refusal was a failed read, not the handoff.
    assert await inspect_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket") == "lookup_failed"
    assert await column(session, "state-1", "handoff_code") is not None
    await session.execute(text("UPDATE oauth_flows SET handoff_expires_at = now() - interval '1 minute' WHERE id = 'state-1'"))
    assert await inspect_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket") == "handoff_expired"

    class Broken:
      def begin_nested(self) -> Any:
        raise RuntimeError("x")

    assert await inspect_oauth_flow_handoff(Broken(), handoff_id, ORIGIN, "skatteverket") == "lookup_failed"  # type: ignore[arg-type]


class TestPeek:
  async def test_reads_a_live_state_identity_without_writing_with_the_same_liveness_predicate(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    assert await peek_oauth_flow_state(session, "state-1", "skatteverket") == OAuthFlowIdentity(user_id=flow.user_id, company_id=flow.company_id, origin=ORIGIN)
    assert await column(session, "state-1", "used_at") is None
    assert await peek_oauth_flow_state(session, "state-1", "other") is None  # type: ignore[arg-type]
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    assert await peek_oauth_flow_state(session, "state-1", "skatteverket") is None

  async def test_reads_a_live_handoff_identity_bound_to_the_origin_without_writing(self, session: AsyncSession) -> None:
    flow = await flow_for(session)
    await consume_oauth_flow_state(session, "state-1", "skatteverket")
    handoff_id = await mint_oauth_flow_handoff(session, flow, provider_code="code-1")
    assert await peek_oauth_flow_handoff(session, handoff_id, ORIGIN, "skatteverket") == OAuthFlowIdentity(
      user_id=flow.user_id, company_id=flow.company_id, origin=ORIGIN
    )
    assert await peek_oauth_flow_handoff(session, handoff_id, "https://other.example", "skatteverket") is None
    assert await column(session, "state-1", "handoff_code") is not None

  async def test_returns_null_for_no_row_or_a_query_error(self, session: AsyncSession) -> None:
    assert await peek_oauth_flow_state(session, "s", "skatteverket") is None

    class Broken:
      async def execute(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("x")

    assert await peek_oauth_flow_handoff(Broken(), "h", ORIGIN, "skatteverket") is None  # type: ignore[arg-type]


class TestPurge:
  async def test_deletes_only_rows_nothing_can_consume_any_more(self, session: AsyncSession) -> None:
    await flow_for(session, "live")
    await flow_for(session, "stale", ttl_seconds=-2 * 3600)
    await flow_for(session, "recent-handoff", ttl_seconds=-2 * 3600)
    await session.execute(
      text(
        """
          UPDATE oauth_flows SET used_at = now(), handoff_id = 'h-recent', handoff_code = 'x',
          handoff_expires_at = now() - interval '10 minutes' WHERE id = 'recent-handoff'
        """
      )
    )
    await flow_for(session, "old-handoff", ttl_seconds=-2 * 3600)
    await session.execute(
      text(
        """
          UPDATE oauth_flows SET used_at = now(), handoff_id = 'h-old', handoff_code = 'x',
          handoff_expires_at = now() - interval '2 hours' WHERE id = 'old-handoff'
        """
      )
    )
    await purge_expired_oauth_flows(session)
    left = (await session.execute(text("SELECT id FROM oauth_flows WHERE id IN ('live','stale','recent-handoff','old-handoff') ORDER BY id"))).scalars().all()
    assert left == ["live", "recent-handoff"]
