"""Accounted's src/lib/auth/__tests__/api-keys.test.ts against api.api_keys.service.

The TS mocked the validate_and_increment_api_key RPC's answer; the row-interpreting cases do the same here by
replacing api.api_keys.service.validate_and_increment_api_key with the row (malformed rows included), and the RPC's
own port is exercised against real Postgres at the end of this file. getActiveCompanyId (tenancy, a stub) is a
recorder.
"""

import re
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from api.api_keys import service
from api.api_keys.service import (
  API_KEY_SCOPES,
  DEFAULT_OAUTH_SCOPES,
  DEFAULT_SCOPES,
  OAUTH_MCP_KEY_NAME,
  RATE_LIMIT_RETRY_AFTER_SECONDS,
  STAGING_SCOPES,
  TOOL_SCOPE_MAP,
  ApiKeyAuth,
  ApiKeyError,
  ApiKeyRateLimit,
  ApiKeyServiceAccount,
  CredentialActor,
  allowlist_reaches_company,
  api_key_refusal,
  credential_actor,
  derive_rotated_credentials,
  extract_bearer_token,
  find_stage_approve_conflict,
  generate_api_key,
  has_scope,
  hash_api_key,
  hash_refresh_token,
  validate_and_increment_api_key,
  validate_api_key,
  validate_scopes,
)
from api.companies import service as companies_service
from api.tests.fixtures.pg import insert_company, insert_company_member, insert_user
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

HEX64 = re.compile(r"^[0-9a-f]{64}$")


class TestGenerateApiKey:
  def test_returns_key_starting_with_gnubok_sk(self) -> None:
    assert generate_api_key()[0].startswith("gnubok_sk_")

  def test_returns_64_char_hex_sha256_hash(self) -> None:
    assert HEX64.match(generate_api_key()[1])

  def test_returns_prefix_of_key_prefix_plus_8_chars(self) -> None:
    key, _, prefix = generate_api_key()
    assert prefix == key[: len("gnubok_sk_") + 8]

  def test_generates_unique_keys_on_successive_calls(self) -> None:
    a, b = generate_api_key(), generate_api_key()
    assert a[0] != b[0] and a[1] != b[1]

  def test_hash_matches_hash_api_key(self) -> None:
    key, hash_, _ = generate_api_key()
    assert hash_api_key(key) == hash_


class TestHashApiKey:
  def test_returns_64_char_hex_string(self) -> None:
    assert HEX64.match(hash_api_key("gnubok_sk_test-key"))

  def test_is_deterministic_for_same_input(self) -> None:
    assert hash_api_key("gnubok_sk_same") == hash_api_key("gnubok_sk_same")

  def test_produces_different_hashes_for_different_inputs(self) -> None:
    assert hash_api_key("gnubok_sk_a") != hash_api_key("gnubok_sk_b")


class TestExtractBearerToken:
  def test_extracts_token_from_valid_bearer_header(self) -> None:
    assert extract_bearer_token("Bearer my-secret-token") == "my-secret-token"

  def test_returns_none_when_no_authorization_header(self) -> None:
    assert extract_bearer_token(None) is None

  def test_returns_none_when_header_is_not_bearer_scheme(self) -> None:
    assert extract_bearer_token("Basic dXNlcjpwYXNz") is None

  def test_handles_token_with_special_characters(self) -> None:
    assert extract_bearer_token("Bearer gnubok_sk_abc+def/ghi=jkl") == "gnubok_sk_abc+def/ghi=jkl"


class TestValidateScopes:
  def test_returns_none_for_null_input(self) -> None:
    assert validate_scopes(None) is None

  def test_returns_none_for_undefined_input(self) -> None:
    assert validate_scopes(None) is None

  def test_returns_none_for_non_array_input(self) -> None:
    assert validate_scopes("transactions:read") is None
    assert validate_scopes(42) is None
    assert validate_scopes({"scope": "transactions:read"}) is None

  def test_filters_to_only_valid_api_key_scopes(self) -> None:
    assert validate_scopes(["transactions:read", "invalid:scope", "reports:read"]) == ["transactions:read", "reports:read"]

  def test_returns_none_when_no_valid_scopes_remain_after_filter(self) -> None:
    assert validate_scopes(["invalid:scope", "also:invalid"]) is None

  def test_preserves_valid_scopes_from_mixed_input(self) -> None:
    assert validate_scopes(["customers:write", "bogus", "invoices:read"]) == ["customers:write", "invoices:read"]


class TestHasScope:
  def test_returns_true_when_scope_present_in_array(self) -> None:
    assert has_scope(["transactions:read", "reports:read"], "transactions:read") is True

  def test_returns_false_when_scope_absent(self) -> None:
    assert has_scope(["transactions:read", "reports:read"], "invoices:write") is False


class TestFindStageApproveConflict:
  def test_returns_none_when_approve_scope_is_absent(self) -> None:
    assert find_stage_approve_conflict(["invoices:write", "reports:read"]) is None

  def test_returns_none_when_approve_scope_present_but_no_staging_scope(self) -> None:
    assert find_stage_approve_conflict(["pending_operations:approve", "reports:read"]) is None

  def test_returns_the_offending_staging_scope_when_both_are_present(self) -> None:
    assert find_stage_approve_conflict(["invoices:write", "pending_operations:approve"]) == "invoices:write"

  def test_treats_every_staging_scope_as_a_conflict_alongside_approve(self) -> None:
    for staging in STAGING_SCOPES:
      assert find_stage_approve_conflict([staging, "pending_operations:approve"]) == staging

  def test_does_not_treat_agent_write_as_a_staging_scope(self) -> None:
    assert "agent:write" not in STAGING_SCOPES
    assert find_stage_approve_conflict(["agent:write", "pending_operations:approve"]) is None


class TestAgentWriteScope:
  def test_is_a_registered_scope_with_a_swedish_label_and_description(self) -> None:
    assert API_KEY_SCOPES["agent:write"]["label"] == "Agent: skriv"
    assert isinstance(API_KEY_SCOPES["agent:write"]["description"], str)

  def test_maps_the_memory_write_tools_to_agent_write(self) -> None:
    assert TOOL_SCOPE_MAP["gnubok_remember_fact"] == "agent:write"
    assert TOOL_SCOPE_MAP["gnubok_forget_fact"] == "agent:write"

  def test_keeps_gnubok_get_agent_briefing_on_agent_read(self) -> None:
    assert TOOL_SCOPE_MAP["gnubok_get_agent_briefing"] == "agent:read"

  def test_is_excluded_from_the_default_scope_grants(self) -> None:
    assert "agent:write" not in DEFAULT_SCOPES
    assert "agent:write" not in DEFAULT_OAUTH_SCOPES


# ── validateApiKey ───────────────────────────────────────────────────────────────────────────────────────────

KEY = "gnubok_sk_test-key-value"


class Rpc:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.row: dict[str, Any] | None | Exception = None
    self.heals: list[tuple[Any, Any]] = []
    self.active: Any = None

    async def fake(session: Any, key_hash: str) -> dict[str, Any] | None:
      if isinstance(self.row, Exception):
        raise self.row
      return self.row

    async def get_active_company_id(session: Any, user_id: Any, facts: Any = None) -> Any:
      if isinstance(self.active, Exception):
        raise self.active
      return self.active

    monkeypatch.setattr(service, "validate_and_increment_api_key", fake)
    monkeypatch.setattr(companies_service, "get_active_company_id", get_active_company_id)


@pytest.fixture
def rpc(monkeypatch: pytest.MonkeyPatch) -> Rpc:
  return Rpc(monkeypatch)


def base_row(**overrides: Any) -> dict[str, Any]:
  return {"user_id": "user-123", "company_id": "company-456", "scopes": ["transactions:read"], "rate_limited": False} | overrides


def auth(**overrides: Any) -> ApiKeyAuth:
  values: dict[str, Any] = {
    "user_id": "user-123",
    "company_id": "company-456",
    "api_key_id": None,
    "api_key_name": None,
    "scopes": ["transactions:read"],
    "mode": "live",
    "unattended_commit_limit": None,
    "allowed_company_ids": None,
    "read_only_company_ids": None,
  }
  return ApiKeyAuth(**(values | overrides))


@pytest.mark.asyncio
class TestValidateApiKey:
  async def test_rejects_keys_not_starting_with_gnubok_sk(self, session: AsyncSession) -> None:
    assert await validate_api_key(session, "invalid-key-format") == ApiKeyError("Invalid API key format", 401)

  async def test_rejects_a_refresh_token_presented_as_bearer(self, session: AsyncSession) -> None:
    result = await validate_api_key(session, "gnubok_rt_some_refresh_token")
    assert isinstance(result, ApiKeyError) and result.status == 401 and "Refresh token" in result.error

  async def test_rejects_when_rpc_returns_error(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = RuntimeError("db error")
    assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)

  async def test_rejects_when_rpc_returns_empty_data(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = None
    assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)

  async def test_returns_rate_limit_error_with_the_upper_bound_wait_when_the_row_carries_none(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = {"user_id": "u1", "company_id": "c1", "scopes": None, "rate_limited": True}
    assert await validate_api_key(session, KEY) == ApiKeyError(
      "Rate limit exceeded",
      429,
      rate_limit=ApiKeyRateLimit(retry_after_seconds=RATE_LIMIT_RETRY_AFTER_SECONDS, limit_per_minute=None, api_key_id=None, user_id="u1", company_id="c1"),
    )

  async def test_returns_the_seconds_left_in_the_window_and_the_key_limit_when_the_row_carries_them(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = {
      "user_id": "u1",
      "company_id": "c1",
      "api_key_id": "key-1",
      "scopes": None,
      "rate_limited": True,
      "rate_limit_per_minute": 100,
      "retry_after_seconds": 17,
    }
    assert await validate_api_key(session, KEY) == ApiKeyError(
      "Rate limit exceeded",
      429,
      rate_limit=ApiKeyRateLimit(retry_after_seconds=17, limit_per_minute=100, api_key_id="key-1", user_id="u1", company_id="c1"),
    )

  async def test_never_answers_a_wait_above_the_window_length_or_below_one_second(self, session: AsyncSession, rpc: Rpc) -> None:
    for stored, expected in [(600, 60), (0, 60), (-3, 60), ("17", 60)]:
      rpc.row = {"user_id": "u1", "company_id": "c1", "scopes": None, "rate_limited": True, "retry_after_seconds": stored}
      result = await validate_api_key(session, KEY)
      assert isinstance(result, ApiKeyError) and result.rate_limit is not None
      assert result.rate_limit.retry_after_seconds == expected

  async def test_returns_user_id_company_id_scopes_on_success(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(scopes=["transactions:read", "reports:read"])
    assert await validate_api_key(session, KEY) == auth(scopes=["transactions:read", "reports:read"])

  async def test_falls_back_to_default_scopes_when_row_scopes_is_null(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(scopes=None)
    assert await validate_api_key(session, KEY) == auth(scopes=DEFAULT_SCOPES)

  async def test_surfaces_mode_from_the_rpc_row(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(api_key_id="ak_1", api_key_name="CI test key", mode="test")
    assert await validate_api_key(session, KEY) == auth(api_key_id="ak_1", api_key_name="CI test key", mode="test")

  async def test_surfaces_a_positive_ceiling_from_the_rpc_row(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(unattended_commit_limit="25000.00")
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and result.unattended_commit_limit == 25000

  async def test_reads_anything_that_is_not_a_positive_number_as_no_ceiling(self, session: AsyncSession, rpc: Rpc) -> None:
    for raw in [None, 0, -1, "abc", {}]:
      rpc.row = base_row(unattended_commit_limit=raw)
      result = await validate_api_key(session, KEY)
      assert isinstance(result, ApiKeyAuth) and result.unattended_commit_limit is None

  async def test_surfaces_the_allowlist_from_the_rpc_row(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(allowed_company_ids=["company-456", "company-789"])
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and result.allowed_company_ids == ["company-456", "company-789"]

  async def test_reads_an_absent_or_null_value_as_no_allowlist(self, session: AsyncSession, rpc: Rpc) -> None:
    for row in [base_row(), base_row(allowed_company_ids=None)]:
      rpc.row = row
      result = await validate_api_key(session, KEY)
      assert isinstance(result, ApiKeyAuth) and result.allowed_company_ids is None

  async def test_refuses_the_key_when_the_allowlist_is_present_but_empty_or_malformed(self, session: AsyncSession, rpc: Rpc) -> None:
    for raw in [[], "company-456", {"0": "x"}, [42], [""]]:
      rpc.row = base_row(allowed_company_ids=raw)
      assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)

  async def test_surfaces_the_read_only_companies_from_the_rpc_row(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(allowed_company_ids=["company-456", "company-789"], read_only_company_ids=["company-789"])
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth)
    assert (result.allowed_company_ids, result.read_only_company_ids) == (["company-456", "company-789"], ["company-789"])

  async def test_reads_an_absent_or_null_value_as_no_read_only_company(self, session: AsyncSession, rpc: Rpc) -> None:
    for row in [base_row(allowed_company_ids=["company-456"]), base_row(allowed_company_ids=["company-456"], read_only_company_ids=None)]:
      rpc.row = row
      result = await validate_api_key(session, KEY)
      assert isinstance(result, ApiKeyAuth) and result.read_only_company_ids is None

  async def test_refuses_the_key_when_the_read_only_list_is_unreadable_or_outside_the_allowlist(self, session: AsyncSession, rpc: Rpc) -> None:
    cases: list[tuple[Any, Any]] = [
      (["company-456"], []),
      (["company-456"], "company-456"),
      (["company-456"], [42]),
      (["company-456"], ["company-789"]),
      (None, ["company-456"]),
    ]
    for allowed, read_only in cases:
      rpc.row = base_row(allowed_company_ids=allowed, read_only_company_ids=read_only)
      assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)

  async def test_binds_the_key_to_the_users_company_once_one_exists_and_heals_the_row(self, session: AsyncSession, rpc: Rpc) -> None:
    owner = await insert_user(session)
    company = await insert_company(session, owner)
    key_id = (
      await session.execute(text("INSERT INTO api_keys (user_id, key_hash, key_prefix) VALUES (:u, 'h-unbound', 'p') RETURNING id"), {"u": owner})
    ).scalar_one()
    rpc.row = base_row(user_id=str(owner), company_id=None, api_key_id=str(key_id), api_key_name="MCP-klient (OAuth)", mode="live")
    rpc.active = company
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and result.company_id == str(company)
    assert (await session.execute(text("SELECT company_id FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one() == company

  async def test_only_an_unbound_row_is_ever_rewritten(self, session: AsyncSession, rpc: Rpc) -> None:
    owner = await insert_user(session)
    bound_to, other = await insert_company(session, owner), await insert_company(session, owner)
    key_id = (
      await session.execute(
        text("INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix) VALUES (:u, :c, 'h-bound', 'p') RETURNING id"), {"u": owner, "c": bound_to}
      )
    ).scalar_one()
    rpc.row = base_row(user_id=str(owner), company_id=None, api_key_id=str(key_id))
    rpc.active = other
    await validate_api_key(session, KEY)
    assert (await session.execute(text("SELECT company_id FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one() == bound_to

  async def test_returns_company_id_none_while_the_user_still_has_no_company(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(company_id=None, api_key_id="ak_1")
    rpc.active = None
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and result.company_id is None

  async def test_treats_a_failed_company_resolution_as_still_unbound(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(company_id=None, api_key_id="ak_1")
    rpc.active = RuntimeError("db blip")
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and result.company_id is None and result.user_id == "user-123"

  async def test_skips_the_heal_when_the_row_has_no_api_key_id(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(company_id=None)
    rpc.active = UUID("00000000-0000-4000-8000-000000000789")
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and result.company_id == "00000000-0000-4000-8000-000000000789"


# ── validate_and_increment_api_key (the RPC's port, real Postgres) ───────────────────────────────────────────


async def _key(session: AsyncSession, **cols: Any) -> tuple[UUID, UUID, UUID, str]:
  owner = await insert_user(session)
  company = await insert_company(session, owner)
  await insert_company_member(session, company, owner, "owner")
  key, key_hash, prefix = generate_api_key()
  values = {"u": owner, "c": company, "h": key_hash, "p": prefix, "rpm": cols.get("rpm", 100)}
  key_id = (
    await session.execute(
      text("INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, rate_limit_rpm) VALUES (:u, :c, :h, :p, :rpm) RETURNING id"), values
    )
  ).scalar_one()
  return owner, company, key_id, key


@pytest.mark.asyncio
class TestValidateAndIncrementApiKey:
  async def test_counts_requests_inside_the_window_and_refuses_when_full(self, session: AsyncSession) -> None:
    _, company, key_id, key = await _key(session, rpm=2)
    first = await validate_and_increment_api_key(session, hash_api_key(key))
    assert first is not None and first["rate_limited"] is False and first["company_id"] == company
    second = await validate_and_increment_api_key(session, hash_api_key(key))
    assert second is not None and second["rate_limited"] is False
    third = await validate_and_increment_api_key(session, hash_api_key(key))
    assert third is not None and third["rate_limited"] is True
    assert (await session.execute(text("SELECT request_count FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one() == 2

  async def test_the_window_is_counted_in_redis(self, session: AsyncSession) -> None:
    from api.api_keys.service import api_key_window
    from api.redis import create_redis

    _, _, key_id, key = await _key(session, rpm=5)
    for _ in range(3):
      assert (await validate_and_increment_api_key(session, hash_api_key(key))) is not None
    redis = create_redis("script")
    try:
      assert await redis.get(api_key_window.key(str(key_id))) == "3"
      assert 0 < await redis.pttl(api_key_window.key(str(key_id))) <= 60_000
    finally:
      await redis.aclose()

  async def test_falls_back_to_the_row_window_when_redis_is_down(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.api_keys.service import api_key_window

    async def down(api_key_id: str) -> None:
      return None

    monkeypatch.setattr(api_key_window, "hit", down)
    _, _, key_id, key = await _key(session, rpm=2)
    results = [await validate_and_increment_api_key(session, hash_api_key(key)) for _ in range(3)]
    assert [r["rate_limited"] for r in results if r is not None] == [False, False, True]
    assert (await session.execute(text("SELECT request_count FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one() == 2

  async def test_unknown_or_revoked_keys_return_nothing(self, session: AsyncSession) -> None:
    assert await validate_and_increment_api_key(session, hash_api_key("gnubok_sk_nope")) is None
    _, _, key_id, key = await _key(session)
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": key_id})
    assert await validate_and_increment_api_key(session, hash_api_key(key)) is None

  async def test_a_key_does_not_outlive_its_membership(self, session: AsyncSession) -> None:
    owner, company, _, key = await _key(session)
    await session.execute(text("DELETE FROM company_members WHERE user_id = :u AND company_id = :c"), {"u": owner, "c": company})
    assert await validate_and_increment_api_key(session, hash_api_key(key)) is None

  async def test_a_restricted_key_falls_back_to_its_first_reachable_allowed_company(self, session: AsyncSession) -> None:
    owner, company, key_id, key = await _key(session)
    second = await insert_company(session, owner)
    await insert_company_member(session, second, owner, "member")
    await session.execute(text("INSERT INTO api_key_companies (api_key_id, company_id, access) VALUES (:k, :c, 'read')"), {"k": key_id, "c": second})
    row = await validate_and_increment_api_key(session, hash_api_key(key))
    assert row is not None
    assert (row["company_id"], row["allowed_company_ids"], row["read_only_company_ids"]) == (second, [second], [second])
    assert company != second

  async def test_answers_the_wait_left_in_the_redis_window(self, session: AsyncSession) -> None:
    _, _, _, key = await _key(session, rpm=1)
    first = await validate_and_increment_api_key(session, hash_api_key(key))
    assert first is not None and first["rate_limited"] is False and first["retry_after_seconds"] is None
    limited = await validate_and_increment_api_key(session, hash_api_key(key))
    assert limited is not None and limited["rate_limited"] is True
    assert 1 <= limited["retry_after_seconds"] <= 60 and limited["rate_limit_per_minute"] == 1

  async def test_answers_the_wait_left_in_the_row_window_when_redis_is_down(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.api_keys.service import api_key_window

    async def down(api_key_id: str) -> None:
      return None

    monkeypatch.setattr(api_key_window, "hit", down)
    _, _, key_id, key = await _key(session, rpm=1)
    await session.execute(text("UPDATE api_keys SET request_count = 1, rate_limit_window_start = now() - interval '45 seconds' WHERE id = :k"), {"k": key_id})
    limited = await validate_and_increment_api_key(session, hash_api_key(key))
    assert limited is not None and limited["rate_limited"] is True and limited["retry_after_seconds"] == 15

  async def test_returns_the_key_client_and_agent_identity(self, session: AsyncSession) -> None:
    _, _, key_id, key = await _key(session)
    row = await validate_and_increment_api_key(session, hash_api_key(key))
    assert row is not None and row["service_account_id"] is None and row["service_account_name"] is None and row["client"] is None
    stored = (await session.execute(text("SELECT agent_identity_id FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one()
    assert stored is not None and row["agent_identity_id"] == stored

  async def test_a_paused_agent_gets_no_row_and_is_not_counted(self, session: AsyncSession) -> None:
    owner, _, key_id, key = await _key(session)
    await session.execute(
      text("UPDATE agent_identities SET paused_at = now(), paused_by = :u WHERE id = (SELECT agent_identity_id FROM api_keys WHERE id = :k)"),
      {"u": owner, "k": key_id},
    )
    assert await validate_and_increment_api_key(session, hash_api_key(key)) is None
    assert (await session.execute(text("SELECT request_count FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one() == 0
    assert await api_key_refusal(session, hash_api_key(key)) == "AGENT_PAUSED"

  async def test_a_service_account_key_reaches_exactly_its_company_while_the_account_is_active(self, session: AsyncSession) -> None:
    owner, company, _, _ = await _key(session)
    other = await insert_company(session, owner)
    await insert_company_member(session, other, owner, "owner")
    account = (
      await session.execute(
        text("INSERT INTO service_accounts (company_id, name, sponsor_user_id, created_by) VALUES (:c, 'Nattlig synk', :u, :u) RETURNING id"),
        {"c": company, "u": owner},
      )
    ).scalar_one()
    _, key_hash, prefix = generate_api_key()
    await session.execute(
      text("INSERT INTO api_keys (user_id, company_id, key_hash, key_prefix, service_account_id) VALUES (:u, :c, :h, :p, :sa)"),
      {"u": owner, "c": company, "h": key_hash, "p": prefix, "sa": account},
    )
    row = await validate_and_increment_api_key(session, key_hash)
    assert row is not None
    assert (row["company_id"], row["allowed_company_ids"], row["read_only_company_ids"]) == (company, [company], None)
    assert (row["service_account_id"], row["service_account_name"]) == (account, "Nattlig synk")
    assert await api_key_refusal(session, key_hash) is None

    # The sponsor steps down to member: the account is suspended, and the refusal says so.
    await session.execute(text("UPDATE company_members SET role = 'member' WHERE company_id = :c AND user_id = :u"), {"c": company, "u": owner})
    assert await validate_and_increment_api_key(session, key_hash) is None
    assert await api_key_refusal(session, key_hash) == "SERVICE_ACCOUNT_SUSPENDED"

  async def test_an_oauth_key_without_allowlist_is_unbound_when_its_membership_is_gone(self, session: AsyncSession) -> None:
    owner, company, key_id, key = await _key(session)
    await session.execute(text("UPDATE api_keys SET refresh_token_hash = 'rt-hash' WHERE id = :k"), {"k": key_id})
    await session.execute(text("DELETE FROM company_members WHERE user_id = :u AND company_id = :c"), {"u": owner, "c": company})
    row = await validate_and_increment_api_key(session, hash_api_key(key))
    assert row is not None and row["company_id"] is None
    assert (await session.execute(text("SELECT company_id FROM api_keys WHERE id = :k"), {"k": key_id})).scalar_one() is None

  async def test_an_oauth_key_with_an_allowlist_still_fails_closed(self, session: AsyncSession) -> None:
    owner, company, key_id, key = await _key(session)
    await session.execute(text("UPDATE api_keys SET refresh_token_hash = 'rt-hash' WHERE id = :k"), {"k": key_id})
    await session.execute(text("INSERT INTO api_key_companies (api_key_id, company_id) VALUES (:k, :c)"), {"k": key_id, "c": company})
    await session.execute(text("DELETE FROM company_members WHERE user_id = :u AND company_id = :c"), {"u": owner, "c": company})
    assert await validate_and_increment_api_key(session, hash_api_key(key)) is None

  async def test_api_key_refusal_has_nothing_to_say_about_unknown_or_ordinary_keys(self, session: AsyncSession) -> None:
    assert await api_key_refusal(session, hash_api_key("gnubok_sk_nope")) is None
    _, _, _, key = await _key(session)
    assert await api_key_refusal(session, hash_api_key(key)) is None


# ── deriveRotatedCredentials (crm#1043) ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def server_secret(monkeypatch: pytest.MonkeyPatch) -> None:
  from api.settings import settings

  monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "test-service-role-secret")


@pytest.mark.usefixtures("server_secret")
class TestDeriveRotatedCredentials:
  def test_rotates_the_same_refresh_token_into_the_same_pair_every_time(self) -> None:
    assert derive_rotated_credentials("gnubok_rt_presented") == derive_rotated_credentials("gnubok_rt_presented")

  def test_returns_well_formed_tokens_whose_hashes_are_what_the_database_stores(self) -> None:
    c = derive_rotated_credentials("gnubok_rt_presented")
    assert re.fullmatch(r"gnubok_rt_[A-Za-z0-9_-]{43}", c.refresh_token)
    assert re.fullmatch(r"gnubok_sk_[A-Za-z0-9_-]{43}", c.key)
    assert c.refresh_hash == hash_refresh_token(c.refresh_token)
    assert c.key_hash == hash_api_key(c.key)
    assert c.key_prefix == c.key[: len("gnubok_sk_") + 8]

  def test_gives_different_tokens_a_different_successor_and_never_the_token_itself(self) -> None:
    a, b = derive_rotated_credentials("gnubok_rt_one"), derive_rotated_credentials("gnubok_rt_two")
    assert a.refresh_token != b.refresh_token and a.key != b.key
    assert a.refresh_token != "gnubok_rt_one"
    assert a.key[len("gnubok_sk_") :] != a.refresh_token[len("gnubok_rt_") :]

  def test_cannot_be_computed_without_the_server_secret(self, monkeypatch: pytest.MonkeyPatch) -> None:
    from api.settings import settings

    with_secret = derive_rotated_credentials("gnubok_rt_presented")
    monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "another-secret")
    assert derive_rotated_credentials("gnubok_rt_presented").refresh_token != with_secret.refresh_token
    monkeypatch.setattr(settings, "CREDENTIALS_ENCRYPTION_KEY", "")
    with pytest.raises(ValueError, match="CREDENTIALS_ENCRYPTION_KEY"):
      derive_rotated_credentials("gnubok_rt_presented")


# ── allowlistReachesCompany ──────────────────────────────────────────────────────────────────────────────────

COMPANY = "aaaaaaaa-0000-4000-8000-000000000001"
OTHER = "bbbbbbbb-0000-4000-8000-000000000002"


class TestAllowlistReachesCompany:
  def test_lets_a_key_without_a_company_list_into_every_company(self) -> None:
    assert allowlist_reaches_company(None, COMPANY) is True

  def test_lets_a_key_with_a_list_into_the_companies_on_it_and_no_other(self) -> None:
    assert allowlist_reaches_company([OTHER, COMPANY], COMPANY) is True
    assert allowlist_reaches_company([OTHER], COMPANY) is False

  def test_compares_ids_without_case(self) -> None:
    assert allowlist_reaches_company([COMPANY.upper()], COMPANY) is True
    assert allowlist_reaches_company([COMPANY], COMPANY.upper()) is True

  def test_lets_a_list_that_is_present_and_empty_into_nothing(self) -> None:
    assert allowlist_reaches_company([], COMPANY) is False


# ── validateApiKey: agent identities and service accounts ────────────────────────────────────────────────────


class Refusal:
  def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
    self.code: str | None | Exception = None
    self.calls: list[str] = []

    async def fake(session: Any, key_hash: str) -> str | None:
      self.calls.append(key_hash)
      if isinstance(self.code, Exception):
        raise self.code
      return self.code

    monkeypatch.setattr(service, "api_key_refusal", fake)


@pytest.fixture
def refusal(monkeypatch: pytest.MonkeyPatch) -> Refusal:
  return Refusal(monkeypatch)


@pytest.mark.asyncio
class TestAgentIdentities:
  async def test_returns_the_agent_identity_and_the_client_the_key_belongs_to(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(api_key_id="ak_oauth", api_key_name=OAUTH_MCP_KEY_NAME, agent_identity_id="identity-1", client="claude")
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth)
    assert (result.user_id, result.agent_identity_id, result.client) == ("user-123", "identity-1", "claude")

  async def test_answers_a_paused_agent_403_agent_paused_not_the_bare_401(self, session: AsyncSession, rpc: Rpc, refusal: Refusal) -> None:
    rpc.row, refusal.code = None, "AGENT_PAUSED"
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyError) and (result.status, result.code) == (403, "AGENT_PAUSED")
    assert re.search("paused", result.error, re.IGNORECASE)

  async def test_ignores_a_refusal_code_it_does_not_know(self, session: AsyncSession, rpc: Rpc, refusal: Refusal) -> None:
    rpc.row, refusal.code = None, "SOMETHING_NEW"
    assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)


class TestServiceAccounts:
  @pytest.mark.asyncio
  async def test_returns_the_service_account_the_key_belongs_to(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = base_row(
      user_id="sponsor-1",
      api_key_id="ak_sa",
      api_key_name="Nyckel 1",
      scopes=["invoices:read"],
      allowed_company_ids=["company-456"],
      read_only_company_ids=None,
      service_account_id="sa-1",
      service_account_name="Nattlig fakturasynk",
    )
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth)
    assert (result.user_id, result.allowed_company_ids) == ("sponsor-1", ["company-456"])
    assert result.service_account == ApiKeyServiceAccount(id="sa-1", name="Nattlig fakturasynk")

  @pytest.mark.asyncio
  async def test_answers_a_suspended_service_account_with_its_own_code(self, session: AsyncSession, rpc: Rpc, refusal: Refusal) -> None:
    rpc.row, refusal.code = None, "SERVICE_ACCOUNT_SUSPENDED"
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyError) and (result.status, result.code) == (403, "SERVICE_ACCOUNT_SUSPENDED")
    assert refusal.calls == [hash_api_key(KEY)]

  @pytest.mark.asyncio
  async def test_falls_back_to_the_bare_401_when_the_refusal_lookup_fails(self, session: AsyncSession, rpc: Rpc, refusal: Refusal) -> None:
    rpc.row, refusal.code = None, RuntimeError("function not found")
    assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)

  @pytest.mark.asyncio
  async def test_does_not_look_up_a_refusal_when_the_validation_itself_failed(self, session: AsyncSession, rpc: Rpc, refusal: Refusal) -> None:
    rpc.row = RuntimeError("db error")
    assert await validate_api_key(session, KEY) == ApiKeyError("Invalid API key", 401)
    assert refusal.calls == []

  def test_names_the_actor_service_account_for_a_service_account_key_api_key_otherwise(self) -> None:
    synk = ApiKeyServiceAccount(id="sa-1", name="Synk")
    assert credential_actor(api_key_name="Nyckel 1", service_account=synk) == CredentialActor("service_account", "Synk")
    assert credential_actor(api_key_name="Nyckel 1", service_account=None) == CredentialActor("api_key", "Nyckel 1")
    assert credential_actor(service_account=None) == CredentialActor("api_key", "Unnamed API key")

  @pytest.mark.asyncio
  async def test_reads_a_registered_clients_own_name_once_for_the_records(self, session: AsyncSession, rpc: Rpc) -> None:
    owner = await insert_user(session)
    registration = (
      await session.execute(
        text("INSERT INTO oauth_client_registrations (user_id, client_name, redirect_uri) VALUES (:u, 'Egen klient', 'https://e.example/cb') RETURNING id"),
        {"u": owner},
      )
    ).scalar_one()
    client = f"registered:{registration}"
    rpc.row = base_row(api_key_name=OAUTH_MCP_KEY_NAME, client=client)
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and (result.client, result.client_name) == (client, "Egen klient (registered client)")

  @pytest.mark.asyncio
  async def test_names_a_partners_key_by_the_partner_without_the_registered_client_suffix(self, session: AsyncSession, rpc: Rpc) -> None:
    await session.execute(text("INSERT INTO oauth_partner_clients (slug, name, host, path, match) VALUES ('acme', 'Acme', 'acme.example.com', '/cb', 'exact')"))
    rpc.row = base_row(api_key_name=OAUTH_MCP_KEY_NAME, client="partner:acme")
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and (result.client, result.client_name) == ("partner:acme", "Acme")
    actor = credential_actor(api_key_name=OAUTH_MCP_KEY_NAME, client="partner:acme", client_name="Acme", service_account=None)
    assert actor.label == "Acme"

  @pytest.mark.asyncio
  async def test_does_not_look_a_built_in_client_up(self, session: AsyncSession, rpc: Rpc, monkeypatch: pytest.MonkeyPatch) -> None:
    async def never(*args: Any) -> Any:
      raise AssertionError("looked up")

    monkeypatch.setattr(service, "partner_client_names", never)
    rpc.row = base_row(api_key_name=OAUTH_MCP_KEY_NAME, client="claude")
    result = await validate_api_key(session, KEY)
    assert isinstance(result, ApiKeyAuth) and (result.client, result.client_name) == ("claude", None)

  def test_names_an_oauth_key_mcp_oauth_with_its_client_whichever_door_reads_it(self) -> None:
    def label(client: str) -> str:
      return credential_actor(api_key_name=OAUTH_MCP_KEY_NAME, client=client, service_account=None).label

    assert credential_actor(api_key_name=OAUTH_MCP_KEY_NAME, client="claude", service_account=None) == CredentialActor("mcp_oauth", "Claude (Anthropic)")
    assert label("chatgpt") == "ChatGPT (OpenAI)"
    assert label("squidler") == "Squidler"
    assert label("celemine") == "Celemine"
    assert label("flytt_extension") == "Flytta till Fortknox"
    assert label("native_app") == "App"

  def test_names_a_registered_client_by_its_own_name(self) -> None:
    actor = credential_actor(
      api_key_name=OAUTH_MCP_KEY_NAME,
      client="registered:11111111-1111-4111-8111-111111111111",
      client_name="Egen klient (registered client)",
      service_account=None,
    )
    assert actor == CredentialActor("mcp_oauth", "Egen klient (registered client)")

  def test_keeps_the_reserved_name_on_a_connector_whose_client_is_not_known(self) -> None:
    assert credential_actor(api_key_name=OAUTH_MCP_KEY_NAME, client=None, service_account=None) == CredentialActor("mcp_oauth", OAUTH_MCP_KEY_NAME)
    assert credential_actor(api_key_name=OAUTH_MCP_KEY_NAME, client="something-new", service_account=None).label == OAUTH_MCP_KEY_NAME

  def test_never_names_a_service_account_an_oauth_key_whatever_the_key_is_called(self) -> None:
    actor = credential_actor(api_key_name=OAUTH_MCP_KEY_NAME, service_account=ApiKeyServiceAccount(id="sa-1", name="Synk"))
    assert actor == CredentialActor("service_account", "Synk")

  def test_carries_the_keys_unattended_ceiling_so_every_door_the_request_reaches_is_bound_by_it(self) -> None:
    assert credential_actor(api_key_name="Nyckel 1", service_account=None, unattended_commit_limit=Decimal(5000)) == CredentialActor(
      "api_key", "Nyckel 1", unattended_commit_limit=Decimal(5000)
    )
    actor = credential_actor(service_account=ApiKeyServiceAccount(id="sa-1", name="Synk"), unattended_commit_limit=Decimal(5000))
    assert (actor.type, actor.unattended_commit_limit) == ("service_account", Decimal(5000))
    assert credential_actor(api_key_name="Nyckel 1", service_account=None, unattended_commit_limit=None) == CredentialActor("api_key", "Nyckel 1")
