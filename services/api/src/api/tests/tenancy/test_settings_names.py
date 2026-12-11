"""Port of src/lib/company/__tests__/settings-names.test.ts (4 cases), ported early by tenancy.api.05 with
api.companies.settings_names. The companies and their company_settings rows are in the migrated database; the reads
are counted by wrapping the session's execute, as the TS counted its mock's `.in()` calls."""

from typing import Any
from uuid import UUID

import pytest
from api.common.db.context import DBContext, set_session_context
from api.companies.settings_names import fetch_company_settings_names
from api.models.user import User
from api.tests.tenancy.conftest import make_company
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio


async def set_name(session: AsyncSession, company_id: UUID, name: str | None) -> None:
  await session.execute(
    text("INSERT INTO company_settings (company_id, company_name) VALUES (:c, :n) ON CONFLICT (company_id) DO UPDATE SET company_name = EXCLUDED.company_name"),
    {"c": company_id, "n": name},
  )


async def many_companies(session: AsyncSession, user: User, count: int) -> list[str]:
  rows = (
    await session.execute(
      text("""
        INSERT INTO companies (name, entity_type, created_by)
        SELECT 'Bolag ' || i, 'aktiebolag', :u FROM generate_series(1, :n) AS i
        RETURNING id::text
      """),
      {"u": user.id, "n": count},
    )
  ).scalars()
  ids = list(rows)
  await session.execute(
    text("""
      INSERT INTO company_settings (company_id, company_name) SELECT CAST(id AS uuid), upper(id) FROM unnest(CAST(:ids AS text[])) AS id
      ON CONFLICT (company_id) DO UPDATE SET company_name = EXCLUDED.company_name
    """),
    {"ids": ids},
  )
  return ids


def count_reads(session: AsyncSession, monkeypatch: pytest.MonkeyPatch, *, fail_on: int | None = None) -> list[int]:
  sizes: list[int] = []
  execute = session.execute

  async def counted(statement: Any, params: Any = None, *args: Any, **kwargs: Any) -> Any:
    if isinstance(params, dict) and "ids" in params and "company_settings" in str(statement):
      sizes.append(len(params["ids"]))
      if fail_on == len(sizes):
        raise SQLAlchemyError("boom")
    return await execute(statement, params, *args, **kwargs)

  monkeypatch.setattr(session, "execute", counted)
  return sizes


class TestFetchCompanySettingsNames:
  async def test_names_the_company_ids_and_keeps_the_callers_own(
    self, session: AsyncSession, user: User, other_user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    alfa = await make_company(session, user, name="Alfa", active=False)
    unnamed = await make_company(session, user, name="Utan namn", active=False)
    foreign = await make_company(session, other_user, name="Främmande", active=False)
    await set_name(session, alfa, "Alfa AB")
    await set_name(session, unnamed, None)
    await set_name(session, foreign, "Främmande AB")
    await set_session_context(session, DBContext(user_id=user.id, actor_type="user"))
    reads = count_reads(session, monkeypatch)
    rows = await fetch_company_settings_names(session, [alfa, unnamed, foreign])
    assert sorted(rows, key=lambda r: r["company_name"] or "") == sorted(
      [{"company_id": str(alfa), "company_name": "Alfa AB"}, {"company_id": str(unnamed), "company_name": None}], key=lambda r: r["company_name"] or ""
    )
    # company_settings_select: a company the caller is no member of is never answered.
    assert reads == [3]

  async def test_reads_nothing_when_the_caller_has_no_companies(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = count_reads(session, monkeypatch)
    assert await fetch_company_settings_names(session, []) == []
    assert reads == []

  async def test_asks_for_each_company_once_and_keeps_every_filter_inside_the_bound(
    self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch
  ) -> None:
    ids = await many_companies(session, user, 320)
    reads = count_reads(session, monkeypatch)
    rows = await fetch_company_settings_names(session, [*ids, ids[0], ids[1]], as_user=False)
    assert reads == [150, 150, 20]
    assert len(rows) == 320
    assert len({r["company_id"] for r in rows}) == 320

  async def test_keeps_the_names_it_could_read_when_one_read_fails(self, session: AsyncSession, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    ids = await many_companies(session, user, 200)
    count_reads(session, monkeypatch, fail_on=1)
    rows = await fetch_company_settings_names(session, ids, as_user=False)
    assert sorted(r["company_id"] for r in rows) == sorted(ids[150:])
