"""Accounted's src/lib/auth/__tests__/api-keys.test.ts against api.api_keys.service.

The TS mocked the validate_and_increment_api_key RPC's answer; the row-interpreting cases do the same here by
replacing api.api_keys.service.validate_and_increment_api_key with the row (malformed rows included), and the RPC's
own port is exercised against real Postgres at the end of this file. getActiveCompanyId (tenancy, a stub) is a
recorder.
"""

import re
from typing import Any
from uuid import UUID

import pytest
from api.api_keys import service
from api.api_keys.service import (
  API_KEY_SCOPES,
  DEFAULT_OAUTH_SCOPES,
  DEFAULT_SCOPES,
  STAGING_SCOPES,
  TOOL_SCOPE_MAP,
  ApiKeyAuth,
  ApiKeyError,
  extract_bearer_token,
  find_stage_approve_conflict,
  generate_api_key,
  has_scope,
  hash_api_key,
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

  async def test_returns_rate_limit_error_when_rate_limited_is_true(self, session: AsyncSession, rpc: Rpc) -> None:
    rpc.row = {"user_id": "u1", "company_id": "c1", "scopes": None, "rate_limited": True}
    assert await validate_api_key(session, KEY) == ApiKeyError("Rate limit exceeded", 429)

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
