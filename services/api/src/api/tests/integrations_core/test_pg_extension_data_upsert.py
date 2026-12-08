"""Port of tests/pg/extension-data-upsert.pg.test.ts: the extension_data upsert target.

Since 20260330130000 the only unique key on extension_data is (company_id, extension_id, key): the multi-tenant
refactor dropped the table's original `unique(user_id, extension_id, key)`. The generic extension data route kept the
old user-scoped conflict target, so every save raised 42P10. Here the first case saves through the ported route
(POST /extensions/{sector}/{slug}/data), and the second runs the old target as raw SQL.

The TS ran its statements as a company member under RLS; Fortknox has no end-user database role (PLAN 4.1 step 4), so
the request runs through RequestContext and the company scope instead. The file's last two cases test
defaultConstraintName of tests/schema/schema-guard.ts, which platform.knowledge.02 replaced (SQLAlchemy models,
real-Postgres tests and the schema_diff gate), so they have no subject here.
"""

from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

EXTENSION_ID = "general/tic"


def upsert_sql(conflict_target: str) -> str:
  """The statement PostgREST issued for .upsert({ user_id, company_id, extension_id, key, value }, { onConflict })."""
  return f"""INSERT INTO extension_data (user_id, company_id, extension_id, key, value)
    VALUES (:u, :c, :e, :k, CAST(:v AS jsonb))
    ON CONFLICT ({conflict_target}) DO UPDATE SET
      user_id = EXCLUDED.user_id,
      company_id = EXCLUDED.company_id,
      extension_id = EXCLUDED.extension_id,
      key = EXCLUDED.key,
      value = EXCLUDED.value
    RETURNING value"""


class TestExtensionDataUpsert:
  async def test_saving_the_same_key_twice_keeps_one_row_with_the_latest_value(self, client: httpx.AsyncClient, session: AsyncSession, company: UUID) -> None:
    await client.post(f"/extensions/{EXTENSION_ID}/data", json={"key": "profile", "value": {"step": 1}})
    second = await client.post(f"/extensions/{EXTENSION_ID}/data", json={"key": "profile", "value": {"step": 2}})
    assert second.status_code == 200
    assert second.json()["data"]["value"] == {"step": 2}

    rows = (
      await session.execute(
        text("SELECT value FROM extension_data WHERE company_id = :c AND extension_id = :e AND key = 'profile'"),
        {"c": company, "e": EXTENSION_ID},
      )
    ).all()
    assert [tuple(r) for r in rows] == [({"step": 2},)]

  async def test_the_old_user_scoped_target_matches_no_constraint_42p10(self, session: AsyncSession, company: UUID) -> None:
    user_id = (await session.execute(text("SELECT created_by FROM companies WHERE id = :c"), {"c": company})).scalar_one()
    with pytest.raises(DBAPIError) as raised:
      async with session.begin_nested():
        await session.execute(
          text(upsert_sql("user_id, extension_id, key")),
          {"u": user_id, "c": company, "e": EXTENSION_ID, "k": "profile", "v": '{"step": 1}'},
        )
    assert raised.value.orig is not None
    assert getattr(raised.value.orig.__cause__, "sqlstate", None) == "42P10"
