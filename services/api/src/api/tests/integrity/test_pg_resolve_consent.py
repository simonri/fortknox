"""Port of src/lib/providers/__tests__/resolve-consent.pg.test.ts.

Regression guard: resolveConsent()'s optimistic-concurrency rotation once selected `id` from
provider_consent_tokens, whose primary key is `consent_id` and which has no `id` column. Postgres rejected the whole
statement after the provider had already rotated the refresh token, breaking the consent for good. The real query
shapes run against the migrated schema here.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from api.tests.fixtures.pg import refused, seed_company
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EXPIRES_AT = datetime(2020, 1, 1, tzinfo=UTC)


async def _seed_consent_with_token(session: AsyncSession) -> UUID:
  seeded = await seed_company(session)
  consent_id = uuid4()
  await session.execute(
    text("INSERT INTO provider_consents (id, company_id, name, status, provider) VALUES (:id, :c, :name, 1, 'fortnox')"),
    {"id": consent_id, "c": seeded.company_id, "name": f"pg-real-{consent_id}"},
  )
  await session.execute(
    text("""
      INSERT INTO provider_consent_tokens (consent_id, provider, access_token, refresh_token, token_expires_at)
      VALUES (:id, 'fortnox', 'old-access', 'old-refresh', :expires)
    """),
    {"id": consent_id, "expires": EXPIRES_AT},
  )
  return consent_id


async def test_the_rotation_update_returning_consent_id_is_valid_and_matches_the_row(session: AsyncSession) -> None:
  consent_id = await _seed_consent_with_token(session)
  # resolveConsent()'s guarded update: consent_id is the primary key, so returning it succeeds and names the row.
  rows = (
    await session.execute(
      text("""
        UPDATE provider_consent_tokens
           SET access_token = :access, refresh_token = :refresh, token_expires_at = :new_expires
         WHERE consent_id = :id AND token_expires_at = :expires
        RETURNING consent_id
      """),
      {"access": "new-access", "refresh": "new-refresh", "new_expires": datetime(2030, 1, 1, tzinfo=UTC), "id": consent_id, "expires": EXPIRES_AT},
    )
  ).all()
  assert len(rows) == 1
  assert rows[0][0] == consent_id


async def test_there_is_no_id_column_to_select(session: AsyncSession) -> None:
  consent_id = await _seed_consent_with_token(session)
  async with refused(session, match=r"(?i)column .*id.* does not exist"):
    await session.execute(text("SELECT id FROM provider_consent_tokens WHERE consent_id = :id"), {"id": consent_id})
