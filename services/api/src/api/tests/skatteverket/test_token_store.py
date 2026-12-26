"""Ports of src/extensions/general/skatteverket/__tests__/token-store.test.ts and token-store-reconsent.test.ts: the stored BankID tokens
as real, encrypted rows."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from api.skatteverket.auth_error import SkatteverketAuthError, StoredTokenVersion, TokenRow
from api.skatteverket.token_store import SkatteverketTokens, delete_tokens, get_tokens, mark_needs_reconsent, store_tokens
from api.tests.banking.ingest_world import failing_statement
from api.tests.fixtures.pg import insert_company_member, insert_user
from api.tests.skatteverket.world import World
from sqlalchemy import text

pytestmark = pytest.mark.asyncio

EXPIRES_AT = round(datetime(2026, 11, 13, 12, tzinfo=UTC).timestamp() * 1000)


@pytest_asyncio.fixture
async def company(world: World) -> str:
  return await world.company("5560000000")


async def colleague(world: World, company: str) -> UUID:
  """Another member of the company: every write below must leave their token alone."""
  user_id = await insert_user(world.session)
  await insert_company_member(world.session, UUID(company), user_id, "member")
  await world.token(company, user_id=user_id)
  return user_id


async def tokens_of(world: World, company: str) -> dict[UUID, tuple[str, str | None]]:
  result = await world.session.execute(text("SELECT user_id, status, last_error_code FROM skatteverket_tokens WHERE company_id = :c"), {"c": company})
  return {row.user_id: (row.status, row.last_error_code) for row in result}


class TestGetTokens:
  async def test_none_when_no_row_exists(self, world: World, company: str) -> None:
    assert await get_tokens(world.session, world.user.id, company) is None

  async def test_a_row_that_cannot_be_decrypted_is_token_corrupted_naming_that_row(self, world: World, company: str) -> None:
    row_id = await world.token(company, refresh_count=4)
    await world.session.execute(
      text("UPDATE skatteverket_tokens SET access_token = 'this-is-not-valid-base64url-ciphertext', refresh_token = NULL WHERE id = :id"), {"id": row_id}
    )
    with pytest.raises(SkatteverketAuthError, match="BankID") as corrupted:
      await get_tokens(world.session, world.user.id, company)
    assert corrupted.value.code == "TOKEN_CORRUPTED"
    assert corrupted.value.token_row == TokenRow(str(world.user.id), StoredTokenVersion(row_id, 4))


class TestMarkNeedsReconsent:
  async def test_flags_only_the_stored_token_the_verdict_was_reached_on(self, world: World, company: str) -> None:
    """A job that lost a refresh race decided on a row the winner, or a new consent starting at 0 again, has replaced."""
    replaced = StoredTokenVersion(await world.token(company), 0)
    current = StoredTokenVersion(await world.token(company), 0)
    other = await colleague(world, company)

    for stale in (replaced, StoredTokenVersion(current.row_id, 1)):
      await mark_needs_reconsent(world.session, world.user.id, company, "SESSION_EXPIRED", stale)
      assert (await tokens_of(world, company))[world.user.id] == ("active", None)

    await mark_needs_reconsent(world.session, world.user.id, company, "SESSION_EXPIRED", current)
    assert await tokens_of(world, company) == {world.user.id: ("needs_reconsent", "SESSION_EXPIRED"), other: ("active", None)}
    at = await world.session.execute(text("SELECT last_error_at FROM skatteverket_tokens WHERE id = :id"), {"id": current.row_id})
    assert at.scalar_one() is not None

  async def test_flags_the_row_whatever_its_version_when_the_verdict_names_none(self, world: World, company: str) -> None:
    await world.token(company, refresh_count=3)
    other = await colleague(world, company)
    await mark_needs_reconsent(world.session, world.user.id, company, "MISSING_SCOPE")
    assert await tokens_of(world, company) == {world.user.id: ("needs_reconsent", "MISSING_SCOPE"), other: ("active", None)}


class TestStoredTokenVersion:
  async def test_store_tokens_answers_the_id_of_the_row_it_inserted(self, world: World, company: str) -> None:
    replaced = await world.token(company)
    row_id = await store_tokens(world.session, world.user.id, SkatteverketTokens("a", "r", EXPIRES_AT, 2, "momsdeklaration"), company)
    assert row_id != replaced
    row = await world.token_row(company)
    assert row is not None
    assert (str(row["id"]), row["refresh_count"]) == (row_id, 2)
    assert {row["access_token"], row["refresh_token"]}.isdisjoint({"a", "r"})
    stored = await get_tokens(world.session, world.user.id, company)
    assert stored is not None
    assert (stored.access_token, stored.refresh_token, stored.expires_at, stored.scope) == ("a", "r", EXPIRES_AT, "momsdeklaration")
    assert stored.version == StoredTokenVersion(row_id, 2)

  async def test_deletes_only_the_named_row_or_every_row_of_the_pair(self, world: World, company: str) -> None:
    await world.token(company)
    other = await colleague(world, company)
    await delete_tokens(world.session, world.user.id, company, str(uuid4()))
    assert set(await tokens_of(world, company)) == {world.user.id, other}
    await delete_tokens(world.session, world.user.id, company, await world.token(company))
    assert set(await tokens_of(world, company)) == {other}
    await world.token(company)
    await delete_tokens(world.session, world.user.id, company)
    assert set(await tokens_of(world, company)) == {other}

  async def test_raises_when_the_delete_fails(self, world: World, company: str) -> None:
    row_id = await world.token(company)
    async with failing_statement(world.session, "DELETE FROM skatteverket_tokens", "connection reset"):
      with pytest.raises(RuntimeError, match="Failed to delete Skatteverket tokens: "):
        await delete_tokens(world.session, world.user.id, company, row_id)
    assert set(await tokens_of(world, company)) == {world.user.id}
