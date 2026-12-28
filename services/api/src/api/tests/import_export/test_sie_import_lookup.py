"""Earlier imports and remembered account mappings (ports of src/lib/import/__tests__/sie-import-prior-imports.test.ts,
sie-import.load-mappings.test.ts and sie-import.save-mappings.test.ts). The mocks' recorded payloads are the rows Postgres
holds here: saveMappings once wrote none for four months, without user_id and without a word."""

from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from api.accounts.ops import sqlstate
from api.models.user import User
from api.sie import import_lookup
from api.sie.import_lookup import check_duplicate_period_import, find_overlapping_period_imports, load_mappings, save_mappings
from api.tests.banking.conftest import refuse
from api.tests.fixtures.pg import insert_company, insert_user
from api.tests.import_export.sie_files import mapping, sek
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio

YEAR = ("2025-01-01", "2025-12-31")


async def add_import(session: AsyncSession, company: UUID, user: User, imported: datetime | None, **values: Any) -> str:
  row = {
    "company_id": company,
    "user_id": user.id,
    "filename": "old.se",
    "file_hash": uuid4().hex,
    "sie_type": 4,
    "status": "completed",
    "fiscal_year_start": date(2025, 1, 1),
    "fiscal_year_end": date(2025, 12, 31),
    "imported_at": imported,
    **values,
  }
  return str(
    (await session.execute(text(f"INSERT INTO sie_imports ({', '.join(row)}) VALUES ({', '.join(f':{c}' for c in row)}) RETURNING id"), row)).scalar_one()
  )


def day(month: int) -> datetime:
  return datetime(2026, month, 1, tzinfo=UTC)


class TestOverlappingImports:
  async def test_answers_every_one_or_none(self, session: AsyncSession, company: UUID, user: User) -> None:
    assert await find_overlapping_period_imports(session, company, *YEAR) == []
    whole = await add_import(session, company, user, day(6))
    broken = await add_import(session, company, user, day(5), fiscal_year_start=date(2025, 7, 1), fiscal_year_end=date(2026, 6, 30))
    await add_import(session, company, user, day(7), fiscal_year_start=date(2024, 1, 1), fiscal_year_end=date(2024, 12, 31))
    await add_import(session, company, user, day(7), status="failed")
    assert [row["id"] for row in await find_overlapping_period_imports(session, company, *YEAR)] == [whole, broken]

  async def test_newest_first_with_ties_settled(self, session: AsyncSession, company: UUID, user: User) -> None:
    undated = await add_import(session, company, user, None)
    ids = [await add_import(session, company, user, day(5), created_at=day(month)) for month in (3, 4)]
    tied = sorted([await add_import(session, company, user, day(6), created_at=day(1)) for _ in range(3)], key=UUID, reverse=True)
    found = [row["id"] for row in await find_overlapping_period_imports(session, company, *YEAR)]
    assert found == [*tied, ids[1], ids[0], undated]

  async def test_a_failed_read_raises(self, session: AsyncSession, company: UUID) -> None:
    # An empty answer would let a replacement import on top of rows it never saw.
    await session.execute(text("ALTER TABLE sie_imports RENAME TO sie_imports_hidden"))
    with pytest.raises(Exception, match="sie_imports"):
      await find_overlapping_period_imports(session, company, *YEAR)

  async def test_the_years_import_is_the_newest(self, session: AsyncSession, company: UUID, user: User) -> None:
    await add_import(session, company, user, day(5))
    newest = await add_import(session, company, user, day(8))
    found = await check_duplicate_period_import(session, company, *YEAR)
    assert found is not None
    assert found["id"] == newest

  async def test_the_years_import_is_none_when_nothing_overlaps(self, session: AsyncSession, company: UUID) -> None:
    assert await check_duplicate_period_import(session, company, *YEAR) is None


async def stored(session: AsyncSession, company: UUID) -> list[dict[str, Any]]:
  found = await session.execute(
    text(
      "SELECT user_id, company_id, source_account, source_name, target_account, confidence, match_type FROM sie_account_mappings "
      + "WHERE company_id = :c ORDER BY source_account"
    ),
    {"c": company},
  )
  return [dict(row) for row in found.mappings()]


def many(count: int) -> list[dict[str, Any]]:
  return [mapping(str(4000 + i), str(4000 + i)) for i in range(count)]


class TestLoadMappings:
  async def test_answers_every_remembered_mapping(self, session: AsyncSession, company: UUID, user: User) -> None:
    # PostgREST's page was 1,000 rows, and a mapping past it fell back to a suggestion.
    await session.execute(
      text(
        "INSERT INTO sie_account_mappings (user_id, company_id, source_account, target_account) "
        + "SELECT :u, :c, (100000 + i)::text, '4010' FROM generate_series(0, 2499) i"
      ),
      {"u": user.id, "c": company},
    )
    assert [row["source_account"] for row in await load_mappings(session, company)] == [str(100000 + i) for i in range(2500)]

  async def test_only_the_companys_own_by_source_account(self, session: AsyncSession, company: UUID, user: User) -> None:
    other = await insert_company(session, user.id)
    await save_mappings(session, company, [mapping("3001", "3001"), mapping("1910", "1930")], user.id)
    await save_mappings(session, other, [mapping("2440", "2440")], user.id)
    assert [row["source_account"] for row in await load_mappings(session, company)] == ["1910", "3001"]

  async def test_none_are_an_empty_list(self, session: AsyncSession, company: UUID) -> None:
    assert await load_mappings(session, company) == []

  async def test_a_failed_read_raises(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("ALTER TABLE sie_account_mappings RENAME TO sie_account_mappings_hidden"))
    with pytest.raises(Exception) as failed:
      await load_mappings(session, company)
    assert sqlstate(failed.value) == "42P01"


class TestSaveMappings:
  async def test_writes_the_whole_row_and_replaces_an_earlier_one(self, session: AsyncSession, company: UUID, user: User) -> None:
    await save_mappings(session, company, [mapping("1910", "1930", 0.7)], user.id)
    row = {"user_id": user.id, "company_id": company, "source_account": "1910", "source_name": "Konto 1910", "match_type": "exact"}
    assert await stored(session, company) == [{**row, "target_account": "1930", "confidence": sek("0.7")}]
    reviewer = await insert_user(session)
    await save_mappings(session, company, [mapping("1910", "1940", matchType="manual", sourceName="Kassa")], reviewer)
    assert await stored(session, company) == [
      {**row, "user_id": reviewer, "source_name": "Kassa", "target_account": "1940", "confidence": 1, "match_type": "manual"}
    ]

  async def test_does_not_mix_up_the_two_ids(self, session: AsyncSession, company: UUID, user: User) -> None:
    await save_mappings(session, company, [mapping("1910", "1930")], user.id)
    (row,) = await stored(session, company)
    assert (row["company_id"], row["user_id"]) == (company, user.id)
    assert row["user_id"] != row["company_id"]

  async def test_writes_every_batch(self, session: AsyncSession, company: UUID, user: User, monkeypatch: pytest.MonkeyPatch) -> None:
    sizes: list[int] = []
    attempt = import_lookup.attempt

    async def counted(session: AsyncSession, statement: Any, params: Any = None) -> Any:
      sizes.append(len(statement.compile().params) // 7)
      return await attempt(session, statement, params)

    monkeypatch.setattr(import_lookup, "attempt", counted)
    await save_mappings(session, company, many(250), user.id)
    assert sizes == [100, 100, 50]
    rows = await stored(session, company)
    assert (len(rows), {row["user_id"] for row in rows}) == (250, {user.id})

  async def test_leaves_unmapped_accounts_out(self, session: AsyncSession, company: UUID, user: User) -> None:
    await save_mappings(session, company, [mapping("1910", "1930"), mapping("9999", "", 0)], user.id)
    assert [(row["source_account"], row["user_id"]) for row in await stored(session, company)] == [("1910", user.id)]

  async def test_does_not_touch_the_table_when_nothing_is_mapped(self, session: AsyncSession, company: UUID, user: User) -> None:
    await session.execute(text("ALTER TABLE sie_account_mappings RENAME TO sie_account_mappings_hidden"))
    await save_mappings(session, company, [mapping("9999", "", 0)], user.id)

  async def test_a_refused_write_raises(self, session: AsyncSession, company: UUID) -> None:
    with pytest.raises(RuntimeError, match=r"Kunde inte spara kontomappningar: 0 av 1 sparades innan felet \(23503: "):
      await save_mappings(session, company, [mapping("1910", "1930")], uuid4())

  async def test_says_how_many_landed_before_the_failing_batch(self, session: AsyncSession, company: UUID, user: User) -> None:
    # The same account twice in one statement: ON CONFLICT refuses it.
    mappings = [*many(149), many(149)[-1]]
    with pytest.raises(RuntimeError, match=r"100 av 150 sparades innan felet \(21000: "):
      await save_mappings(session, company, mappings, user.id)
    assert len(await stored(session, company)) == 100

  async def test_the_given_user_wins_over_the_session(self, session: AsyncSession, company: UUID, user: User) -> None:
    signed_in = await insert_user(session)
    await session.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": str(signed_in)})
    await save_mappings(session, company, [mapping("1910", "1930")], user.id)
    assert [row["user_id"] for row in await stored(session, company)] == [user.id]

  async def test_the_signed_in_user_is_the_fallback(self, session: AsyncSession, company: UUID) -> None:
    signed_in = await insert_user(session)
    await session.execute(text("SELECT set_config('app.user_id', :u, true)"), {"u": str(signed_in)})
    await save_mappings(session, company, [mapping("1910", "1930")])
    assert [row["user_id"] for row in await stored(session, company)] == [signed_in]

  async def test_refuses_when_nobody_is_known(self, session: AsyncSession, company: UUID) -> None:
    await session.execute(text("SELECT set_config('app.user_id', '', true)"))
    async with refuse(session, "sie_account_mappings", "INSERT"):
      with pytest.raises(RuntimeError, match="user_id saknas"):
        await save_mappings(session, company, [mapping("1910", "1930")])
