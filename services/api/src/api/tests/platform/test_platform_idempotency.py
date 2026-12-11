"""Port of src/lib/api/__tests__/idempotency.test.ts, against the migrated database instead of a Supabase mock."""

import json
from datetime import timedelta
from typing import Any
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
from api.tests.port_manifest import behind_pin
from sqlalchemy import insert, select, update
from sqlalchemy.exc import DBAPIError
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


# ── At the pin: claims and user-scoped keys (lib/api/idempotency.ts at f55bc8614) ─────────────────────────────────
#
# The claim (claim_idempotency_key, a python_service the delta chunk of idempotency.ts ports), the in-progress refusal
# and the per-(user, scope) company-create keys arrive with platform.delta.02. Every case below is behind_pin until
# then; its executor brings api.idempotency (and these names, if it spells them otherwise) to the pin. The TS pinned
# them against a fake of the table and the RPC; these run on the migrated database. Accounted's three fallback cases
# (the RPC missing, unreachable, or answering nothing) stub the database step of the claim, `_claim_in_database` (the
# port of the claim_idempotency_key RPC call): claim_idempotency_key falls back to the lookup on any error it raises
# and on an answer it cannot use, as claimIdempotencyKey does.

IDEMPOTENCY_AT_PIN = behind_pin("files", "src/lib/api/idempotency.ts", "claims, the in-progress refusal and user-scoped company-create keys")


def idem(name: str) -> Any:
  from api.idempotency import service as module

  return getattr(module, name)


async def _rows(session: AsyncSession, user_id: Any) -> list[IdempotencyKey]:
  # populate_existing: the claim settles its row with Core statements, which the session's identity map never sees.
  statement = select(IdempotencyKey).where(IdempotencyKey.user_id == user_id).execution_options(populate_existing=True)
  return list((await session.execute(statement)).scalars())


@IDEMPOTENCY_AT_PIN
class TestCheckIdempotencyKeyInProgress:
  @pytest.mark.asyncio
  async def test_refuses_a_claim_in_progress_with_the_same_hash_never_replaying_it(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await session.execute(
      insert(IdempotencyKey).values(
        user_id=seeded.user_id,
        company_id=seeded.company_id,
        key="key-1",
        request_hash="hash-1",
        response_status=None,
        response_body={},
        state="in_progress",
        expires_at=utc_now() + timedelta(minutes=1),
      )
    )
    with pytest.raises(idem("IdempotencyKeyInProgressError")):
      await check_idempotency_key(session, seeded.user_id, seeded.company_id, "key-1", "hash-1")


@IDEMPOTENCY_AT_PIN
class TestClaimIdempotencyKey:
  @staticmethod
  def company_key(seeded: Seeded, **over: Any) -> Any:
    values = {"user_id": seeded.user_id, "company_id": seeded.company_id, "scope": "api_route", "key": "k", "request_hash": "h", **over}
    return idem("IdempotencyClaimTarget")(**values)

  @classmethod
  def create_key(cls, seeded: Seeded, **over: Any) -> Any:
    return cls.company_key(seeded, **{"company_id": None, "scope": "company_create", **over})

  @staticmethod
  async def holding(session: AsyncSession, target: Any) -> Any:
    outcome = await idem("claim_idempotency_key")(session, target)
    assert outcome.claim is not None, "expected to hold the claim"
    return outcome.claim

  @staticmethod
  async def replay_of(session: AsyncSession, target: Any) -> Any:
    outcome = await idem("claim_idempotency_key")(session, target)
    return outcome.replay

  @pytest.mark.asyncio
  async def test_claims_a_key_never_seen_with_the_claim_ttl_and_marks_the_row_in_progress(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await self.holding(session, self.company_key(seeded))
    [row] = await _rows(session, seeded.user_id)
    assert (row.company_id, row.state, row.response_status) == (seeded.company_id, "in_progress", None)
    ttl = (row.expires_at - utc_now()).total_seconds()
    assert 0 < ttl <= idem("IDEMPOTENCY_CLAIM_TTL_SECONDS")

  @pytest.mark.asyncio
  async def test_refuses_the_same_key_and_request_while_the_claim_is_held_with_a_2_s_retry_hint(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await self.holding(session, self.company_key(seeded))
    with pytest.raises(idem("IdempotencyKeyInProgressError")) as raised:
      await idem("claim_idempotency_key")(session, self.company_key(seeded))
    assert raised.value.code == "IDEMPOTENCY_KEY_IN_PROGRESS"
    assert raised.value.retry_after_seconds == 2

  @pytest.mark.asyncio
  async def test_replays_the_completed_response_24_h_from_completion_and_refuses_another_hash_as_key_reuse(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    claim = await self.holding(session, self.company_key(seeded))
    await claim.complete("success", {"data": {"id": "inv-1"}})
    [row] = await _rows(session, seeded.user_id)
    assert (row.state, row.response_status, row.response_body) == ("completed", "success", {"data": {"id": "inv-1"}})
    assert (row.expires_at - utc_now()).total_seconds() / 3600 > 23.9
    assert await self.replay_of(session, self.company_key(seeded)) == IdempotencyHit(status="success", body={"data": {"id": "inv-1"}})
    with pytest.raises(IdempotencyKeyReuseError):
      await idem("claim_idempotency_key")(session, self.company_key(seeded, request_hash="other"))

  @pytest.mark.asyncio
  async def test_gives_the_key_back_on_release_so_a_retry_claims_it_again(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    claim = await self.holding(session, self.company_key(seeded))
    await claim.release()
    assert await _rows(session, seeded.user_id) == []
    await self.holding(session, self.company_key(seeded))

  @pytest.mark.asyncio
  async def test_takes_over_a_claim_past_its_ttl_whatever_body_it_carried(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    abandoned = await self.holding(session, self.company_key(seeded))
    await session.execute(update(IdempotencyKey).where(IdempotencyKey.user_id == seeded.user_id).values(expires_at=utc_now() - timedelta(seconds=1)))
    fresh = await self.holding(session, self.company_key(seeded, request_hash="another body"))
    [row] = await _rows(session, seeded.user_id)
    assert (row.request_hash, row.state) == ("another body", "in_progress")

    # The overtaken request settling late touches nothing of the new claim.
    await abandoned.complete("success", {"late": True})
    await abandoned.release()
    [row] = await _rows(session, seeded.user_id)
    assert (row.request_hash, row.state) == ("another body", "in_progress")
    await fresh.complete("success", {"fresh": True})
    [row] = await _rows(session, seeded.user_id)
    assert (row.state, row.response_body) == ("completed", {"fresh": True})

  @pytest.mark.asyncio
  async def test_replays_a_company_create_stored_under_the_created_company_whatever_company_it_names(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    created = await seed_company(session)
    claim = await self.holding(session, self.create_key(seeded))
    [row] = await _rows(session, seeded.user_id)
    assert (row.company_id, row.scope, row.state) == (None, "company_create", "in_progress")
    await claim.complete("success", {"data": {"id": str(created.company_id)}}, company_id=created.company_id)
    [row] = await _rows(session, seeded.user_id)
    assert (row.company_id, row.state) == (created.company_id, "completed")
    assert await self.replay_of(session, self.create_key(seeded)) == IdempotencyHit(status="success", body={"data": {"id": str(created.company_id)}})
    with pytest.raises(IdempotencyKeyReuseError):
      await idem("claim_idempotency_key")(session, self.create_key(seeded, request_hash="other"))

  @pytest.mark.asyncio
  async def test_sees_a_company_create_row_from_a_session_scoped_to_another_company(self, session: AsyncSession) -> None:
    # Fortknox's own: the table's policy was per user, so the CompanyScoped hook of a request scoped to the caller's
    # active company must not hide the row a company create stores without a company, or under the one it created.
    from api.companies.scoping import clear_scope, scope_session

    seeded = await seed_company(session)
    created = await seed_company(session)
    scope_session(session, seeded.company_id)
    try:
      claim = await self.holding(session, self.create_key(seeded))
      with pytest.raises(idem("IdempotencyKeyInProgressError")):
        await idem("claim_idempotency_key")(session, self.create_key(seeded))
      await claim.complete("success", {"data": {"id": str(created.company_id)}}, company_id=created.company_id)
      assert await self.replay_of(session, self.create_key(seeded)) == IdempotencyHit(status="success", body={"data": {"id": str(created.company_id)}})
      assert await idem("check_user_scoped_idempotency_key")(session, seeded.user_id, "company_create", "k", "h") is not None
    finally:
      clear_scope(session)

  @pytest.mark.asyncio
  async def test_never_matches_a_company_create_to_a_key_spent_on_a_company_scoped_write_nor_another_user(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)
    await (await self.holding(session, self.company_key(seeded))).complete("success", {})
    await (await self.holding(session, self.create_key(other))).complete("success", {}, company_id=other.company_id)
    await self.holding(session, self.create_key(seeded))

  @pytest.mark.asyncio
  @pytest.mark.parametrize("key", ["\t", " \n ", "\r\n"])
  async def test_claims_a_key_of_tabs_or_newlines_as_btrim_trims_only_spaces(self, session: AsyncSession, key: str) -> None:
    seeded = await seed_company(session)
    answer = await idempotency_service._claim_in_database(session, self.company_key(seeded, key=key))
    assert answer is not None and answer["outcome"] == "claimed"
    [row] = await _rows(session, seeded.user_id)
    assert (row.key, row.state) == (key, "in_progress")

  @pytest.mark.asyncio
  @pytest.mark.parametrize("key", ["", "   "])
  async def test_refuses_a_key_that_is_empty_after_trimming_spaces(self, session: AsyncSession, key: str) -> None:
    seeded = await seed_company(session)
    with pytest.raises(ValueError, match="key"):
      await idempotency_service._claim_in_database(session, self.company_key(seeded, key=key))

  @pytest.mark.asyncio
  async def test_falls_back_to_the_lookup_of_step_1_when_the_claim_cannot_be_made_and_stores_after_the_write(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seeded = await seed_company(session)

    async def missing(*args: Any, **kwargs: Any) -> Any:
      raise DBAPIError("SELECT claim_idempotency_key(...)", {}, Exception("function claim_idempotency_key does not exist"))

    monkeypatch.setattr(idempotency_service, "_claim_in_database", missing)
    claim = await self.holding(session, self.company_key(seeded))
    assert await _rows(session, seeded.user_id) == []
    await claim.complete("success", {"data": {"id": "inv-1"}})
    await claim.release()
    [row] = await _rows(session, seeded.user_id)
    assert (row.company_id, row.key, row.scope, row.state) == (seeded.company_id, "k", "api_route", "completed")

    # The stored response replays, and another body is still key reuse.
    assert await self.replay_of(session, self.company_key(seeded)) == IdempotencyHit(status="success", body={"data": {"id": "inv-1"}})
    with pytest.raises(IdempotencyKeyReuseError):
      await idem("claim_idempotency_key")(session, self.company_key(seeded, request_hash="other"))

  @pytest.mark.asyncio
  async def test_falls_back_for_a_company_create_too_looked_up_per_user_scope_stored_under_the_created_company(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seeded = await seed_company(session)
    created = await seed_company(session)

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
      raise ConnectionError("fetch failed")

    monkeypatch.setattr(idempotency_service, "_claim_in_database", unreachable)
    claim = await self.holding(session, self.create_key(seeded))
    await claim.complete("success", {"data": {"id": str(created.company_id)}}, company_id=created.company_id)
    [row] = await _rows(session, seeded.user_id)
    assert (row.company_id, row.scope) == (created.company_id, "company_create")
    assert await self.replay_of(session, self.create_key(seeded)) == IdempotencyHit(status="success", body={"data": {"id": str(created.company_id)}})

  @pytest.mark.asyncio
  async def test_falls_back_when_the_claim_answers_nothing_usable_never_treating_it_as_held(
    self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    seeded = await seed_company(session)

    async def nothing(*args: Any, **kwargs: Any) -> Any:
      return None

    monkeypatch.setattr(idempotency_service, "_claim_in_database", nothing)
    claim = await self.holding(session, self.company_key(seeded))
    await claim.complete("success", {})
    [row] = await _rows(session, seeded.user_id)
    assert (row.state, row.response_status) == ("completed", "success")

  @pytest.mark.asyncio
  async def test_settles_without_raising_when_the_database_refuses(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    seeded = await seed_company(session)
    claim = await self.holding(session, self.company_key(seeded))

    async def refused(*args: Any, **kwargs: Any) -> Any:
      raise ConnectionResetError("connection reset")

    monkeypatch.setattr(session, "execute", refused)
    assert await claim.complete("success", {}) is None
    assert await claim.release() is None


@IDEMPOTENCY_AT_PIN
class TestCheckUserScopedIdempotencyKey:
  """A company create has no company until it runs: the key is looked up per (user, scope) and the row is stored
  under the company the write created."""

  @pytest.mark.asyncio
  async def test_misses_for_a_key_never_stored(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    assert await idem("check_user_scoped_idempotency_key")(session, seeded.user_id, "company_create", "k", "h") is None

  @pytest.mark.asyncio
  async def test_replays_the_row_stored_under_the_created_company_whatever_company_it_names(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "k", "h", "success", {"data": {"id": "company-new"}}, "company_create")
    hit = await idem("check_user_scoped_idempotency_key")(session, seeded.user_id, "company_create", "k", "h")
    assert hit == IdempotencyHit(status="success", body={"data": {"id": "company-new"}})

  @pytest.mark.asyncio
  async def test_raises_idempotency_key_reuse_error_for_the_same_key_with_another_hash(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "k", "h", "success", {}, "company_create")
    with pytest.raises(IdempotencyKeyReuseError):
      await idem("check_user_scoped_idempotency_key")(session, seeded.user_id, "company_create", "k", "other")

  @pytest.mark.asyncio
  async def test_never_matches_a_key_spent_on_a_company_scoped_write_nor_another_user(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)
    await store_idempotency_response(session, seeded.user_id, seeded.company_id, "k", "h", "success", {}, "api_route")
    await store_idempotency_response(session, other.user_id, other.company_id, "k", "h", "success", {}, "company_create")
    assert await idem("check_user_scoped_idempotency_key")(session, seeded.user_id, "company_create", "k", "h") is None
