"""`a.localeCompare(b, 'sv')` for the parties sorts, on Postgres' ICU Swedish collation, and the locale-less
`a.localeCompare(b)` (en_key), which ran in the server's default locale, en-US.

Node's Intl and Postgres' ICU collations come from the same CLDR rules, and the customers list already sorts on
"sv-SE-x-icu" (DECISIONS 2026-11-17). Python has no ICU binding in the dependency set, so the strings a sort needs are
ranked by the database once: equal strings under the collation get one rank, so a stable sort on (…, rank) keeps
Array.prototype.sort's order for ties, as localeCompare returning 0 did.
"""

import re
from collections.abc import Callable, Iterable
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.postgres import AsyncSessionMaker

type SvKey = Callable[[str], int]
type IcuCollation = Literal["sv-SE-x-icu", "en-US-x-icu"]

_sessionmaker: AsyncSessionMaker | None = None


def _own_sessionmaker() -> AsyncSessionMaker:
  global _sessionmaker
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _sessionmaker


async def _ranks(session: AsyncSession, values: list[str], collation: IcuCollation) -> dict[str, int]:
  rows = await session.execute(
    text(f'SELECT s, dense_rank() OVER (ORDER BY s COLLATE "{collation}") AS r FROM unnest(CAST(:values AS text[])) AS s'),
    {"values": values},
  )
  return {s: int(r) for s, r in rows.all()}


async def sv_key(values: Iterable[str], session: AsyncSession | None = None) -> SvKey:
  """A sort key that orders `values` as localeCompare(…, 'sv') does. Without a session (a caller with no database
  work of its own, such as the onboarding company search) one short read runs on a session of its own."""
  return await _key(values, session, "sv-SE-x-icu")


async def sv_numeric_key(values: Iterable[str], session: AsyncSession | None = None) -> SvKey:
  """sv_key for localeCompare(…, 'sv', { numeric: true }): each run of digits is one number ("2-1" before "10-1", "A-01" equal to
  "A-1"). Digits padded to one width order as their numbers under the plain collation."""
  distinct = set(values)
  width = max((len(run) for value in distinct for run in re.findall(r"\d+", value)), default=0)

  def padded(value: str) -> str:
    return re.sub(r"\d+", lambda run: str(int(run[0])).zfill(width), value)

  key = await sv_key((padded(value) for value in distinct), session)
  return lambda value: key(padded(value))


async def en_key(values: Iterable[str], session: AsyncSession | None = None) -> SvKey:
  """sv_key for a localeCompare without a locale: the server's default, en-US."""
  return await _key(values, session, "en-US-x-icu")


async def _key(values: Iterable[str], session: AsyncSession | None, collation: IcuCollation) -> SvKey:
  distinct = sorted(set(values))
  if not distinct:
    return lambda _s: 0
  if session is not None:
    ranks = await _ranks(session, distinct, collation)
  else:
    async with _own_sessionmaker()() as own:
      ranks = await _ranks(own, distinct, collation)
  return lambda s: ranks.get(s, 0)
