"""Port of tests/pg/api-key-stale-company.pg.test.ts: validate_and_increment_api_key (its Python port in
api.api_keys.service) when the key's stored company is gone: archived (a migration reset archives the source company
and hands the user a replacement) or a membership the user no longer has.

Locks in:
  - An OAuth connection (a key with a refresh token) without a company allowlist is unbound instead of refused:
    company_id comes back None and is cleared on the row, so validate_api_key's lazy bind attaches it to the user's
    active company. It never answers with the company that is gone.
  - A manual key keeps failing closed: no row.
  - A restricted key whose stored company is on its allowlist but archived answers with its first live allowed
    company; nothing live left still refuses.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from api.tests.auth.api_key_pg import allow, fresh_hash, validate
from api.tests.fixtures.pg import insert_company, insert_company_member, scalar, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

JAN = datetime(2026, 1, 1, tzinfo=UTC)
FEB = datetime(2026, 2, 1, tzinfo=UTC)


async def insert_api_key(session: AsyncSession, user_id: UUID, company_id: UUID | None, *, oauth: bool) -> tuple[UUID, str]:
  # key_hash and refresh_token_hash are unique: fresh random values per key.
  key_id, key_hash = uuid4(), fresh_hash()
  await session.execute(
    text("""
      INSERT INTO api_keys (id, user_id, company_id, key_hash, key_prefix, name, scopes, refresh_token_hash)
      VALUES (:id, :u, :c, :h, 'gnubok_sk_test', 'pg-real stale company key', ARRAY['companies:read'], :r)
    """),
    {"id": key_id, "u": user_id, "c": company_id, "h": key_hash, "r": uuid4().hex.ljust(64, "1") if oauth else None},
  )
  return key_id, key_hash


async def archive(session: AsyncSession, company_id: UUID) -> None:
  await session.execute(text("UPDATE companies SET archived_at = now() WHERE id = :c"), {"c": company_id})


async def add_company(session: AsyncSession, user_id: UUID) -> UUID:
  company_id = await insert_company(session, user_id)
  await insert_company_member(session, company_id, user_id, "owner")
  return company_id


async def answers(session: AsyncSession, key_hash: str) -> list[dict[str, object]]:
  return [{"company_id": r["company_id"], "allowed_company_ids": r["allowed_company_ids"]} for r in await validate(session, key_hash)]


async def stored_company_id(session: AsyncSession, api_key_id: UUID) -> UUID | None:
  return await scalar(session, "SELECT company_id FROM api_keys WHERE id = :k", k=api_key_id)


UNBOUND = [{"company_id": None, "allowed_company_ids": None}]


class TestOAuthConnectionWhoseCompanyIsGone:
  async def test_unbinds_the_key_when_its_company_is_archived_and_the_user_has_another(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    archived = seeded.company_id
    await add_company(session, seeded.user_id)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, archived, oauth=True)

    assert (await answers(session, key_hash))[0]["company_id"] == archived

    await archive(session, archived)

    assert await answers(session, key_hash) == UNBOUND
    assert await stored_company_id(session, key_id) is None

  async def test_unbinds_the_key_when_the_user_left_its_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    left = seeded.company_id
    await add_company(session, seeded.user_id)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, left, oauth=True)

    await session.execute(text("DELETE FROM company_members WHERE user_id = :u AND company_id = :c"), {"u": seeded.user_id, "c": left})

    assert await answers(session, key_hash) == UNBOUND
    assert await stored_company_id(session, key_id) is None

  async def test_unbinds_the_key_when_the_archived_company_was_the_only_one_and_never_answers_with_it(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    _, key_hash = await insert_api_key(session, seeded.user_id, seeded.company_id, oauth=True)

    await archive(session, seeded.company_id)

    assert await answers(session, key_hash) == UNBOUND
    # A second call reads the unbound row: still no company, no refusal.
    assert await answers(session, key_hash) == UNBOUND

  async def test_records_the_unbinding_in_the_audit_log(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    archived = seeded.company_id
    key_id, key_hash = await insert_api_key(session, seeded.user_id, archived, oauth=True)

    await archive(session, archived)
    await validate(session, key_hash)

    rows = await session.execute(
      text("""
        SELECT old_state ->> 'company_id' AS old_company, new_state ->> 'company_id' AS new_company
          FROM audit_log
         WHERE table_name = 'api_keys' AND record_id = :k AND action = 'UPDATE'
      """),
      {"k": key_id},
    )
    assert [(r.old_company, r.new_company) for r in rows] == [(str(archived), None)]


class TestKeysThatKeepFailingClosed:
  async def test_still_refuses_a_manual_key_whose_company_is_archived(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    archived = seeded.company_id
    await add_company(session, seeded.user_id)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, archived, oauth=False)

    await archive(session, archived)

    assert await answers(session, key_hash) == []
    assert await stored_company_id(session, key_id) == archived


class TestRestrictedKeyWhoseStoredCompanyIsArchived:
  async def test_answers_with_the_first_live_allowed_company(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    archived = seeded.company_id
    still_live = await add_company(session, seeded.user_id)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, archived, oauth=True)
    await allow(session, key_id, archived, JAN)
    await allow(session, key_id, still_live, FEB)

    await archive(session, archived)

    rows = await answers(session, key_hash)
    assert len(rows) == 1
    assert rows[0]["company_id"] == still_live
    assert rows[0]["allowed_company_ids"] == [archived, still_live]

  async def test_refuses_when_no_allowed_company_is_live(self, session: AsyncSession) -> None:
    seeded = await seed_company(session)
    archived = seeded.company_id
    await add_company(session, seeded.user_id)
    key_id, key_hash = await insert_api_key(session, seeded.user_id, archived, oauth=True)
    await allow(session, key_id, archived, JAN)

    await archive(session, archived)

    assert await answers(session, key_hash) == []
    assert await stored_company_id(session, key_id) == archived
