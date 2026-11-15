"""Port of src/lib/api/__tests__/idempotency.test.ts, against the migrated database instead of a Supabase mock."""

import json
from datetime import timedelta
from uuid import uuid4

import pytest
from api.common.utils import utc_now
from api.idempotency import (
  IdempotencyHit,
  IdempotencyKeyReuseError,
  check_idempotency_key,
  cleanup_expired_idempotency_keys,
  hash_request,
  store_idempotency_response,
)
from api.idempotency import service as idempotency_service
from api.models.platform import IdempotencyKey
from api.tests.fixtures.pg import Seeded, insert_company_member, insert_user, scalar, seed_company
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession


class TestHashRequest:
  def test_produces_stable_sha256_for_the_same_payload(self) -> None:
    assert hash_request({"a": 1, "b": "x"}) == hash_request({"a": 1, "b": "x"})

  def test_is_order_independent(self) -> None:
    assert hash_request({"a": 1, "b": 2}) == hash_request({"b": 2, "a": 1})

  def test_detects_different_values(self) -> None:
    assert hash_request({"a": 1}) != hash_request({"a": 2})

  def test_handles_nested_objects_deterministically(self) -> None:
    h1 = hash_request({"outer": {"x": 1, "y": 2}, "list": [1, 2, 3]})
    h2 = hash_request({"list": [1, 2, 3], "outer": {"y": 2, "x": 1}})
    assert h1 == h2

  def test_matches_the_typescript_canonical_json(self) -> None:
    # sha256 of `{"a":1,"b":"x","c":[1.5,true,null],"ö":"å"}`, what canonicalJson + createHash give in Node.
    import hashlib

    expected = hashlib.sha256('{"a":1,"b":"x","c":[1.5,true,null],"ö":"å"}'.encode()).hexdigest()
    assert hash_request({"ö": "å", "c": [1.5, True, None], "b": "x", "a": 1.0}) == expected

  def test_hashes_a_lone_surrogate_as_json_stringify_escapes_it(self) -> None:
    # Node: createHash('sha256').update(JSON.stringify({a: '\ud800'})).digest('hex')
    assert hash_request(json.loads('{"a":"\\ud800"}')) == "89f8ca88ea20e6cd48ed0ab6b731b66377cab0c8fb9a7187ea96ac6813ed24e4"

  def test_prints_large_integers_as_the_double_js_parses(self) -> None:
    # JSON.parse makes 2**60 a double, which JSON.stringify prints as 1152921504606847000.
    import hashlib

    assert hash_request(json.loads('{"n":1152921504606846976}')) == hashlib.sha256(b'{"n":1152921504606847000}').hexdigest()


async def _insert_key(session: AsyncSession, seeded: Seeded, *, request_hash: str, expires_in: timedelta) -> None:
  await session.execute(
    insert(IdempotencyKey).values(
      user_id=seeded.user_id,
      company_id=seeded.company_id,
      key="key-1",
      request_hash=request_hash,
      response_status="success",
      response_body={"foo": "bar"},
      expires_at=utc_now() + expires_in,
    )
  )


class TestCheckIdempotencyKey:
  @pytest.mark.asyncio
  async def test_returns_none_when_no_cached_row_exists(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await check_idempotency_key(session, seeded.user_id, seeded.company_id, "key-1", "hash-1") is None

  @pytest.mark.asyncio
  async def test_returns_cached_body_when_key_and_hash_match(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_key(session, seeded, request_hash="hash-1", expires_in=timedelta(minutes=1))
    result = await check_idempotency_key(session, seeded.user_id, seeded.company_id, "key-1", "hash-1")
    assert result == IdempotencyHit(status="success", body={"foo": "bar"})

  @pytest.mark.asyncio
  async def test_raises_reuse_error_on_hash_mismatch(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_key(session, seeded, request_hash="hash-old", expires_in=timedelta(minutes=1))
    with pytest.raises(IdempotencyKeyReuseError) as raised:
      await check_idempotency_key(session, seeded.user_id, seeded.company_id, "key-1", "hash-new")
    assert raised.value.code == "IDEMPOTENCY_KEY_REUSE"

  @pytest.mark.asyncio
  async def test_treats_expired_rows_as_misses(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await _insert_key(session, seeded, request_hash="hash-1", expires_in=timedelta(minutes=-1))
    assert await check_idempotency_key(session, seeded.user_id, seeded.company_id, "key-1", "hash-1") is None

  @pytest.mark.asyncio
  async def test_scopes_keys_per_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)
    await _insert_key(session, seeded, request_hash="hash-1", expires_in=timedelta(minutes=1))
    assert await check_idempotency_key(session, seeded.user_id, other.company_id, "key-1", "hash-1") is None

  @pytest.mark.asyncio
  async def test_never_reads_another_users_key(self, session: AsyncSession) -> None:
    # The policy idempotency_keys_select_own (auth.uid() = user_id): a member of the same company sending the same key
    # neither gets the other user's cached response nor a reuse error for a different body.
    seeded = await seed_company(session)
    colleague = await insert_user(session)
    await insert_company_member(session, seeded.company_id, colleague, "admin")
    await _insert_key(session, seeded, request_hash="hash-1", expires_in=timedelta(minutes=1))
    assert await check_idempotency_key(session, colleague, seeded.company_id, "key-1", "hash-1") is None
    assert await check_idempotency_key(session, colleague, seeded.company_id, "key-1", "hash-other") is None


class TestStoreIdempotencyResponse:
  @pytest.mark.asyncio
  async def test_writes_the_response_row(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "key-1", "hash-1", "success", {"ok": True})
    row = (await session.execute(select(IdempotencyKey).where(IdempotencyKey.key == "key-1"))).scalar_one()
    assert (row.user_id, row.company_id, row.key, row.request_hash, row.response_status, row.response_body, row.scope) == (
      seeded.user_id,
      seeded.company_id,
      "key-1",
      "hash-1",
      "success",
      {"ok": True},
      "mcp_tool",
    )

  @pytest.mark.asyncio
  async def test_swallows_duplicate_row_races(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(idempotency_service.log, "warning", lambda message, **_: warnings.append(message))
    seeded = await seed_company(session)
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "key-1", "hash-1", "success", {})
    # The second writer hits the unique index (23505): silently OK, and the transaction is still usable.
    assert await store_idempotency_response(session, seeded.user_id, seeded.company_id, "key-1", "hash-1", "success", {}) is None
    assert await scalar(session, "SELECT count(*) FROM idempotency_keys WHERE key = 'key-1'") == 1
    assert warnings == []

  @pytest.mark.asyncio
  async def test_logs_but_does_not_raise_any_other_persist_failure(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(idempotency_service.log, "warning", lambda message, **_: warnings.append(message))
    seeded = await seed_company(session)
    # An unknown user is a foreign-key refusal (23503), not a duplicate.
    await store_idempotency_response(session, uuid4(), seeded.company_id, "key-1", "hash-1", "success", {})
    assert warnings == ["[idempotency] failed to persist response"]
    assert await scalar(session, "SELECT count(*) FROM idempotency_keys") == 0


class TestCleanupExpiredIdempotencyKeys:
  @pytest.mark.asyncio
  async def test_returns_delete_count(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    for i in range(5):
      await store_idempotency_response(session, seeded.user_id, seeded.company_id, f"old-{i}", "h", "success", {})
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "fresh", "h", "success", {})
    await session.execute(update(IdempotencyKey).where(IdempotencyKey.key.like("old-%")).values(expires_at=utc_now() - timedelta(hours=1)))
    assert await cleanup_expired_idempotency_keys(session) == 5
    assert await scalar(session, "SELECT count(*) FROM idempotency_keys") == 1
