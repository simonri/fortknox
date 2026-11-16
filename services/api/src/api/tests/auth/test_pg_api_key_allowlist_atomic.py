"""Port of tests/pg/api-key-allowlist-atomic.pg.test.ts (migration 20260928112722): create_api_key_with_allowlist and
replace_api_key_allowlist, now the Python services in api.api_keys.service (db_objects python_service), against the
real tables.

The RPCs' RAISEs are ApiKeyRpcError with the same messages; "writes NOTHING" still means no api_keys row and no
api_key_companies row afterwards.

Dropped under PLAN 4.1 step 4/5: 'are EXECUTE-denied to anon and authenticated and granted to service_role' and 'are
SECURITY DEFINER with a fixed search_path' (no roles or grants, and no SQL function left to carry either: the API is
the only caller).
"""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest
from api.api_keys.service import ApiKeyRpcError
from api.tests.auth.api_key_pg import allowlist_of, create_key, fresh_hash, keys_with_hash, replace, second_company, validate
from api.tests.fixtures.pg import insert_company, insert_company_member, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


class TestCreateApiKeyWithAllowlist:
  async def test_writes_the_key_row_and_one_allowlist_row_per_company_for_a_valid_list(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    user_id, company_id = seeded.user_id, seeded.company_id
    second = await second_company(session, user_id, "Second AB", "admin")
    key_hash = fresh_hash()

    key_id = await create_key(
      session,
      user_id,
      company_id,
      [company_id, second, company_id],  # duplicate collapses
      key_hash=key_hash,
      name="Restricted key",
      scopes=["companies:read", "reports:read"],
      mode="test",
      client="claude",
      refresh_token_hash="refresh-hash",
      sod_acknowledged_at=datetime(2026, 9, 19, 10, 0, tzinfo=UTC),
      sod_acknowledged_by=user_id,
      unattended_commit_limit=Decimal(2500),
    )

    rows = (
      (
        await session.execute(
          text("""
          SELECT user_id, company_id, key_hash, key_prefix, name, scopes, mode, client, refresh_token_hash, sod_acknowledged_at,
                 sod_acknowledged_by, unattended_commit_limit, rate_limit_rpm, request_count, revoked_at
            FROM api_keys WHERE id = :k
        """),
          {"k": key_id},
        )
      )
      .mappings()
      .all()
    )
    assert len(rows) == 1
    row = dict(rows[0])
    assert isinstance(row.pop("sod_acknowledged_at"), datetime)
    assert row == {
      "user_id": user_id,
      "company_id": company_id,
      "key_hash": key_hash,
      "key_prefix": "gnubok_sk_test",
      "name": "Restricted key",
      "scopes": ["companies:read", "reports:read"],
      "mode": "test",
      "client": "claude",
      "refresh_token_hash": "refresh-hash",
      "sod_acknowledged_by": user_id,
      "unattended_commit_limit": Decimal("2500.00"),
      "rate_limit_rpm": 100,
      "request_count": 0,
      "revoked_at": None,
    }
    assert str(row["unattended_commit_limit"]) == "2500.00"

    assert sorted(await allowlist_of(session, key_id), key=str) == sorted([company_id, second], key=str)

    # The validation RPC sees the same list: the two writes are one unit.
    [validated] = await validate(session, key_hash)
    assert sorted(validated["allowed_company_ids"], key=str) == sorted([company_id, second], key=str)

  async def test_writes_nothing_when_one_listed_company_is_not_a_live_membership_of_the_user(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    stranger = await seed_company(session)
    key_hash = fresh_hash()

    with pytest.raises(ApiKeyRpcError, match="not a live member"):
      await create_key(session, seeded.user_id, seeded.company_id, [seeded.company_id, stranger.company_id], key_hash=key_hash)

    assert await keys_with_hash(session, key_hash) == 0
    count = await scalar(
      session, "SELECT count(*)::int FROM api_key_companies WHERE company_id = :a OR company_id = :b", a=seeded.company_id, b=stranger.company_id
    )
    assert count == 0

  async def test_treats_an_archived_company_as_not_a_membership(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    archived = await insert_company(session, seeded.user_id, name="Archived AB")
    await insert_company_member(session, archived, seeded.user_id, "owner")
    await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": archived})
    key_hash = fresh_hash()

    with pytest.raises(ApiKeyRpcError, match="not a live member"):
      await create_key(session, seeded.user_id, seeded.company_id, [seeded.company_id, archived], key_hash=key_hash)
    assert await keys_with_hash(session, key_hash) == 0

  async def test_refuses_a_default_company_outside_the_allowlist_and_writes_nothing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    second = await second_company(session, seeded.user_id, "Second AB", "owner")
    key_hash = fresh_hash()

    with pytest.raises(ApiKeyRpcError, match="default company .* is not in the allowlist"):
      await create_key(session, seeded.user_id, seeded.company_id, [second], key_hash=key_hash)
    assert await keys_with_hash(session, key_hash) == 0

    # A company-less key cannot be restricted either: no default to reach.
    companyless_hash = fresh_hash()
    with pytest.raises(ApiKeyRpcError, match="default company .* is not in the allowlist"):
      await create_key(session, seeded.user_id, None, [seeded.company_id], key_hash=companyless_hash)
    assert await keys_with_hash(session, companyless_hash) == 0

  async def test_creates_an_unrestricted_key_for_null_and_for_an_empty_list_with_column_defaults_for_null_name_and_mode(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)

    null_list = await create_key(session, seeded.user_id, seeded.company_id, None, name=None, mode=None)
    empty_list = await create_key(session, seeded.user_id, seeded.company_id, [])

    assert await allowlist_of(session, null_list) == []
    assert await allowlist_of(session, empty_list) == []

    row = (await session.execute(text("SELECT name, mode, company_id FROM api_keys WHERE id = :k"), {"k": null_list})).one()
    assert tuple(row) == ("Unnamed key", "live", seeded.company_id)

  async def test_mints_a_company_less_unrestricted_key_oauth_lazy_bind(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id = await create_key(session, seeded.user_id, None, None)
    assert await scalar(session, "SELECT company_id FROM api_keys WHERE id = :k", k=key_id) is None
    assert await allowlist_of(session, key_id) == []


class TestReplaceApiKeyAllowlist:
  async def test_swaps_the_set_drops_what_is_no_longer_listed_adds_what_is_missing_returns_the_new_size(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    user_id, company_id = seeded.user_id, seeded.company_id
    second = await second_company(session, user_id, "Second AB", "member")
    third = await second_company(session, user_id, "Third AB", "member")
    key_id = await create_key(session, user_id, company_id, [company_id, second])

    n = await replace(session, key_id, [company_id, third, third])

    assert n == 2
    assert sorted(await allowlist_of(session, key_id), key=str) == sorted([company_id, third], key=str)

  async def test_leaves_the_old_set_intact_when_one_new_id_is_not_a_live_membership(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    user_id, company_id = seeded.user_id, seeded.company_id
    second = await second_company(session, user_id, "Second AB", "member")
    stranger = await seed_company(session)
    key_id = await create_key(session, user_id, company_id, [company_id, second])

    with pytest.raises(ApiKeyRpcError, match="not a live member"):
      await replace(session, key_id, [company_id, stranger.company_id])

    # Neither the prune nor the insert landed: second is still there, the stranger never arrived.
    assert sorted(await allowlist_of(session, key_id), key=str) == sorted([company_id, second], key=str)

  async def test_clears_every_row_for_null_and_for_an_empty_list_unrestricted(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    key_id = await create_key(session, seeded.user_id, seeded.company_id, [seeded.company_id])

    assert await replace(session, key_id, None) == 0
    assert await allowlist_of(session, key_id) == []

    assert await replace(session, key_id, [seeded.company_id]) == 1
    assert await replace(session, key_id, []) == 0
    assert await allowlist_of(session, key_id) == []

  async def test_validates_against_the_key_user_not_any_other_member_of_the_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    other = await seed_company(session)
    key_id = await create_key(session, seeded.user_id, seeded.company_id, [seeded.company_id])

    with pytest.raises(ApiKeyRpcError, match="not a live member"):
      await replace(session, key_id, [seeded.company_id, other.company_id])
    assert await allowlist_of(session, key_id) == [seeded.company_id]

  async def test_raises_for_a_key_that_does_not_exist_and_for_a_revoked_key_touching_nothing(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)

    with pytest.raises(ApiKeyRpcError, match="does not exist or is revoked"):
      await replace(session, uuid4(), [seeded.company_id])

    key_id = await create_key(session, seeded.user_id, seeded.company_id, [seeded.company_id])
    await session.execute(text("UPDATE api_keys SET revoked_at = now() WHERE id = :k"), {"k": key_id})

    with pytest.raises(ApiKeyRpcError, match="does not exist or is revoked"):
      await replace(session, key_id, None)
    assert await allowlist_of(session, key_id) == [seeded.company_id]
