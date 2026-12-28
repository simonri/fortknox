"""Program version log, `app_releases` (port of src/lib/reports/app-releases.ts). BFNAR 2013:2 p. 9.16: new program versions are
changes to the bookkeeping system that must be dated in the behandlingshistorik. The runtime records each build the first time
it answers a request; a module-level guard keeps it to one write per process and version."""

from datetime import datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.postgres import AsyncSessionMaker, create_async_sessionmaker
from api.postgres import create_async_engine
from api.settings import settings

_recorded_version: str | None = None
_own_sessionmaker: AsyncSessionMaker | None = None


def _sessionmaker() -> AsyncSessionMaker | None:
  """A transaction of the recorder's own (Accounted's service-role client), so a failed write never touches the caller's. None
  under tests, which pass theirs: a row committed outside the test could never be removed (the table is append-only)."""
  global _own_sessionmaker
  if settings.is_testing():
    return None
  if _own_sessionmaker is None:
    _own_sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _own_sessionmaker


async def record_app_release(raw_version: str | None, sessionmaker: AsyncSessionMaker | None = None) -> str | None:
  """recordAppRelease: the version recorded or already known, None when unknown. Never raises: failing to record the version must
  not fail the request carrying it, and the next request tries again."""
  global _recorded_version
  version = raw_version[:12] if raw_version else None
  if not version or version == _recorded_version:
    return version
  try:
    maker = sessionmaker or _sessionmaker()
    if maker is None:
      return version
    async with maker() as session:
      await session.execute(text("INSERT INTO app_releases (version, source) VALUES (:v, 'runtime') ON CONFLICT (version) DO NOTHING"), {"v": version})
      await session.commit()
    _recorded_version = version
  except Exception:
    pass
  return version


def reset_app_release_guard_for_tests() -> None:
  global _recorded_version
  _recorded_version = None


async def fetch_app_releases(session: AsyncSession, *, from_ts: datetime, to_ts: datetime) -> list[dict[str, Any]]:
  """fetchAppReleases: {version, first_seen_at, source} of the versions first seen inside [from_ts, to_ts], oldest first."""
  try:
    rows = await session.execute(
      text("""
        SELECT version, first_seen_at, source FROM app_releases
        WHERE first_seen_at >= :from_ts AND first_seen_at <= :to_ts ORDER BY first_seen_at, version
      """),
      {"from_ts": from_ts, "to_ts": to_ts},
    )
  except Exception as error:
    raise RuntimeError(f"Failed to fetch app releases: {error}") from error
  return [dict(row) for row in rows.mappings()]
