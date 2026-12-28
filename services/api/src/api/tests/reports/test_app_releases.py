"""Port of src/lib/reports/__tests__/app-releases.test.ts: the program version log (BFNAR 2013:2 p. 9.16) over the real table. The
paging past PostgREST's row cap has nothing to page here: one read returns every version."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import Mock

import pytest
import pytest_asyncio
from api.reports import app_version
from api.reports.app_releases import fetch_app_releases, record_app_release, reset_app_release_guard_for_tests
from api.settings import settings
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.asyncio

YEAR = {"from_ts": datetime(2026, 1, 1, tzinfo=UTC), "to_ts": datetime(2026, 12, 31, 23, 59, 59, 999000, tzinfo=UTC)}


@pytest.fixture(autouse=True)
def guard() -> Iterator[None]:
  reset_app_release_guard_for_tests()
  yield
  reset_app_release_guard_for_tests()


@pytest_asyncio.fixture
async def maker(session: AsyncSession) -> AsyncIterator[Mock]:
  """The recorder's sessionmaker, committing into the test's transaction."""
  yield Mock(side_effect=async_sessionmaker(await session.connection(), join_transaction_mode="create_savepoint"))


async def stored(session: AsyncSession) -> list[tuple[str, str]]:
  return [(row.version, row.source) for row in await session.execute(text("SELECT version, source FROM app_releases ORDER BY version"))]


class TestRecordAppRelease:
  async def test_records_the_version_truncated_to_the_build_id(self, session: AsyncSession, maker: Mock) -> None:
    assert await record_app_release("b643e6ce6d4448ccb10b985b1ff3872a77f0dd63", maker) == "b643e6ce6d44"
    assert await stored(session) == [("b643e6ce6d44", "runtime")]

  async def test_writes_once_per_version_then_opens_no_session(self, session: AsyncSession, maker: Mock) -> None:
    for _ in range(3):
      assert await record_app_release("aaaaaaaaaaaa", maker) == "aaaaaaaaaaaa"
    assert maker.call_count == 1
    await record_app_release("bbbbbbbbbbbb", maker)
    assert maker.call_count == 2
    assert [version for version, _ in await stored(session)] == ["aaaaaaaaaaaa", "bbbbbbbbbbbb"]

  async def test_a_version_another_process_recorded_keeps_its_first_sighting(self, session: AsyncSession, maker: Mock) -> None:
    await session.execute(text("INSERT INTO app_releases (version, first_seen_at, source) VALUES ('aaaaaaaaaaaa', TIMESTAMPTZ '2026-03-01 08:00Z', 'runtime')"))
    for _ in range(2):
      await record_app_release("aaaaaaaaaaaa", maker)
    assert maker.call_count == 1
    [row] = await fetch_app_releases(session, **YEAR)
    assert row["first_seen_at"] == datetime(2026, 3, 1, 8, tzinfo=UTC)

  async def test_swallows_a_sessionmaker_that_raises_and_tries_again(self, session: AsyncSession, maker: Mock) -> None:
    broken = Mock(side_effect=RuntimeError("no database"))
    for _ in range(2):
      assert await record_app_release("dddddddddddd", broken) == "dddddddddddd"
    assert broken.call_count == 2
    await record_app_release("dddddddddddd", maker)
    assert await stored(session) == [("dddddddddddd", "runtime")]

  async def test_retries_after_a_failed_write(self, session: AsyncSession, maker: Mock) -> None:
    await session.execute(text("ALTER TABLE app_releases RENAME TO app_releases_gone"))
    await record_app_release("eeeeeeeeeeee", maker)
    await session.execute(text("ALTER TABLE app_releases_gone RENAME TO app_releases"))
    await record_app_release("eeeeeeeeeeee", maker)
    assert maker.call_count == 2
    assert await stored(session) == [("eeeeeeeeeeee", "runtime")]

  @pytest.mark.parametrize("version", [None, ""])
  async def test_does_nothing_when_the_build_is_unknown(self, maker: Mock, version: str | None) -> None:
    assert await record_app_release(version, maker) is None
    maker.assert_not_called()


class TestFetchAppReleases:
  async def seed(self, session: AsyncSession, *releases: tuple[str, str]) -> None:
    for version, seen in releases:
      params: dict[str, Any] = {"v": version, "at": datetime.fromisoformat(seen)}
      await session.execute(text("INSERT INTO app_releases (version, first_seen_at, source) VALUES (:v, :at, 'runtime')"), params)

  async def test_the_versions_first_seen_in_the_window_oldest_first(self, session: AsyncSession) -> None:
    await self.seed(
      session,
      ("aaaaaaaaaaaa", "2026-12-31T23:59:59.999Z"),
      ("cccccccccccc", "2026-03-01T08:00:00Z"),
      ("bbbbbbbbbbbb", "2026-03-01T08:00:00Z"),
      ("dddddddddddd", "2026-01-01T00:00:00Z"),
      ("eeeeeeeeeeee", "2025-12-31T23:59:59Z"),
      ("ffffffffffff", "2027-01-01T00:00:00Z"),
    )
    rows = await fetch_app_releases(session, **YEAR)
    assert [row["version"] for row in rows] == ["dddddddddddd", "bbbbbbbbbbbb", "cccccccccccc", "aaaaaaaaaaaa"]
    assert rows[1] == {"version": "bbbbbbbbbbbb", "first_seen_at": datetime(2026, 3, 1, 8, tzinfo=UTC), "source": "runtime"}

  async def test_returns_thousands_of_versions(self, session: AsyncSession) -> None:
    await session.execute(
      text("""
        INSERT INTO app_releases (version, first_seen_at, source)
        SELECT lpad(i::text, 12, '0'), TIMESTAMPTZ '2026-03-01 08:00Z', 'runtime' FROM generate_series(1, 2007) i
      """)
    )
    rows = await fetch_app_releases(session, **YEAR)
    assert (len(rows), len({row["version"] for row in rows})) == (2007, 2007)

  async def test_raises_on_a_failed_read(self, session: AsyncSession) -> None:
    """A report that silently drops the version log is not a behandlingshistorik."""
    await session.execute(text("ALTER TABLE app_releases RENAME TO app_releases_gone"))
    with pytest.raises(RuntimeError, match='Failed to fetch app releases: .*relation "app_releases" does not exist'):
      await fetch_app_releases(session, **YEAR)


class TestCurrentAppVersion:
  @pytest.mark.parametrize(("release", "version"), [("b643e6ce6d4448ccb10b", "b643e6ce6d44"), ("", None)])
  async def test_the_deployed_commits_first_12_characters(self, monkeypatch: pytest.MonkeyPatch, release: str, version: str | None) -> None:
    monkeypatch.setattr(settings, "RELEASE", release)
    assert app_version.current_app_version() == version
