"""Port of tests/pg/api-key-company-access.pg.test.ts (migration 20260928112724_api_key_companies_access_level):
api_key_companies.access, and the read-only levels through validate_and_increment_api_key,
create_api_key_with_allowlist and replace_api_key_allowlist (the Python ports in api.api_keys.service).

Translated: 'leaves no overload of the old signatures behind' becomes "no SQL function of those names is left": the
three RPCs are Python services (db_objects python_service) and must not survive in the database as a second path.
Dropped under PLAN 4.1 step 4: 'keep the new signatures EXECUTE-denied to anon and authenticated' (no roles, no
grants).
"""

import pytest
from api.api_keys.service import ApiKeyRpcError
from api.tests.auth.api_key_pg import create_key, fresh_hash, keys_with_hash, levels_of, replace, seed_three_companies, validate
from api.tests.fixtures.pg import refused
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

SCOPES = ["companies:read", "invoices:write"]


def _ids(row: dict[str, object]) -> dict[str, object]:
  return {k: row[k] for k in ("company_id", "allowed_company_ids", "read_only_company_ids")}


class TestApiKeyCompaniesAccess:
  async def test_defaults_to_write_and_accepts_only_read_or_write(self, session: AsyncSession) -> None:
    seeded, b, _ = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a], name="pg-real access key", scopes=SCOPES)

    await session.execute(text("INSERT INTO api_key_companies (api_key_id, company_id) VALUES (:k, :c)"), {"k": key_id, "c": b})
    assert (await levels_of(session, key_id))[b] == "write"

    async with refused(session, "api_key_companies_access_check"):
      await session.execute(text("UPDATE api_key_companies SET access = 'admin' WHERE api_key_id = :k"), {"k": key_id})
    async with refused(session, "null value"):
      await session.execute(text("UPDATE api_key_companies SET access = NULL WHERE api_key_id = :k"), {"k": key_id})


class TestValidateAndIncrementApiKeyReadOnlyCompanyIds:
  async def test_is_null_for_an_unrestricted_key_and_for_a_key_with_no_read_only_company(self, session: AsyncSession) -> None:
    seeded, b, _ = await seed_three_companies(session)
    a = seeded.company_id
    unrestricted_hash = fresh_hash()
    await create_key(session, seeded.user_id, a, None, key_hash=unrestricted_hash, scopes=SCOPES)
    restricted_hash = fresh_hash()
    await create_key(session, seeded.user_id, a, [a, b], key_hash=restricted_hash, scopes=SCOPES, read_only_company_ids=[])

    assert [_ids(r) for r in await validate(session, unrestricted_hash)] == [{"company_id": a, "allowed_company_ids": None, "read_only_company_ids": None}]
    [restricted] = await validate(session, restricted_hash)
    assert restricted["company_id"] == a
    assert sorted(restricted["allowed_company_ids"], key=str) == sorted([a, b], key=str)
    assert restricted["read_only_company_ids"] is None

  async def test_lists_the_read_only_companies_in_allowlist_order_and_a_read_only_company_can_be_the_default(self, session: AsyncSession) -> None:
    seeded, b, c = await seed_three_companies(session)
    a = seeded.company_id
    key_hash = fresh_hash()
    await create_key(session, seeded.user_id, a, [a, b, c], key_hash=key_hash, scopes=SCOPES, read_only_company_ids=[c, a])

    rows = await validate(session, key_hash)
    assert len(rows) == 1
    [row] = rows
    assert row["company_id"] == a
    # Rows written in one call share created_at, so the allowlist order falls back to company_id; the read-only list
    # follows that same order.
    allowed = row["allowed_company_ids"]
    assert sorted(allowed, key=str) == sorted([a, b, c], key=str)
    assert row["read_only_company_ids"] == [i for i in allowed if i in (a, c)]


class TestCreateApiKeyWithAllowlistReadOnlyCompanies:
  async def test_writes_each_allowed_company_with_its_level_in_the_same_call(self, session: AsyncSession) -> None:
    seeded, b, c = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b, c], scopes=SCOPES, read_only_company_ids=[b, b, None])

    assert await levels_of(session, key_id) == {a: "write", b: "read", c: "write"}

  async def test_keeps_the_thirteen_parameter_call_working_every_allowed_company_at_write(self, session: AsyncSession) -> None:
    seeded, b, _ = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b], scopes=SCOPES)

    assert await levels_of(session, key_id) == {a: "write", b: "write"}

  async def test_writes_nothing_when_read_only_companies_come_with_an_unrestricted_key(self, session: AsyncSession) -> None:
    seeded, _, _ = await seed_three_companies(session)
    a = seeded.company_id
    key_hash = fresh_hash()

    with pytest.raises(ApiKeyRpcError, match="read-only companies require a company allowlist"):
      await create_key(session, seeded.user_id, a, None, key_hash=key_hash, scopes=SCOPES, read_only_company_ids=[a])
    assert await keys_with_hash(session, key_hash) == 0

  async def test_writes_nothing_when_a_read_only_company_is_outside_the_allowlist(self, session: AsyncSession) -> None:
    seeded, b, c = await seed_three_companies(session)
    a = seeded.company_id
    key_hash = fresh_hash()

    with pytest.raises(ApiKeyRpcError, match="are not in the allowlist"):
      await create_key(session, seeded.user_id, a, [a, b], key_hash=key_hash, scopes=SCOPES, read_only_company_ids=[c])
    assert await keys_with_hash(session, key_hash) == 0


class TestReplaceApiKeyAllowlistLevels:
  async def test_null_keeps_existing_levels_and_gives_newly_added_companies_write(self, session: AsyncSession) -> None:
    seeded, b, c = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b], scopes=SCOPES, read_only_company_ids=[b])

    assert await replace(session, key_id, [a, b, c]) == 3
    assert await levels_of(session, key_id) == {a: "write", b: "read", c: "write"}

  async def test_an_array_sets_the_levels_exactly_and_an_empty_one_lifts_every_read_only_level(self, session: AsyncSession) -> None:
    seeded, b, c = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b], scopes=SCOPES, read_only_company_ids=[b])

    assert await replace(session, key_id, [a, b, c], [a, c]) == 3
    assert await levels_of(session, key_id) == {a: "read", b: "write", c: "read"}

    assert await replace(session, key_id, [a, b, c], []) == 3
    assert await levels_of(session, key_id) == {a: "write", b: "write", c: "write"}

  async def test_refuses_to_make_a_key_with_read_only_companies_unrestricted_unless_told_explicitly(self, session: AsyncSession) -> None:
    seeded, b, _ = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b], scopes=SCOPES, read_only_company_ids=[b])

    with pytest.raises(ApiKeyRpcError, match="has read-only companies"):
      await replace(session, key_id, None)
    with pytest.raises(ApiKeyRpcError, match="has read-only companies"):
      await replace(session, key_id, [])
    assert await levels_of(session, key_id) == {a: "write", b: "read"}

    assert await replace(session, key_id, None, []) == 0
    assert await levels_of(session, key_id) == {}

  async def test_still_clears_a_key_without_read_only_companies_on_a_plain_null(self, session: AsyncSession) -> None:
    seeded, b, _ = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b], scopes=SCOPES)

    assert await replace(session, key_id, None) == 0
    assert await levels_of(session, key_id) == {}

  async def test_leaves_the_old_rows_untouched_when_read_only_ids_are_invalid(self, session: AsyncSession) -> None:
    seeded, b, c = await seed_three_companies(session)
    a = seeded.company_id
    key_id = await create_key(session, seeded.user_id, a, [a, b], scopes=SCOPES, read_only_company_ids=[b])

    with pytest.raises(ApiKeyRpcError, match="are not in the allowlist"):
      await replace(session, key_id, [a, b], [c])
    with pytest.raises(ApiKeyRpcError, match="require a company allowlist"):
      await replace(session, key_id, None, [a])
    assert await levels_of(session, key_id) == {a: "write", b: "read"}


class TestApiKeyAccessLevelRpcs:
  async def test_leaves_no_sql_function_of_the_ported_rpcs_behind(self, session: AsyncSession) -> None:
    rows = await session.execute(
      text("""
        SELECT proname FROM pg_proc
         WHERE pronamespace = 'public'::regnamespace
           AND proname IN ('create_api_key_with_allowlist', 'replace_api_key_allowlist', 'validate_and_increment_api_key')
      """)
    )
    assert rows.all() == []
