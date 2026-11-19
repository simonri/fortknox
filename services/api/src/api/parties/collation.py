"""`a.localeCompare(b, 'sv')` for the parties sorts, on Postgres' ICU Swedish collation.

Node's Intl and Postgres' ICU collations come from the same CLDR rules, and the customers list already sorts on
"sv-SE-x-icu" (DECISIONS 2026-11-17). Python has no ICU binding in the dependency set, so the strings a sort needs are
ranked by the database once: equal strings under the collation get one rank, so a stable sort on (…, rank) keeps
Array.prototype.sort's order for ties, as localeCompare returning 0 did.
"""

from collections.abc import Callable, Iterable

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.postgres import AsyncSessionMaker

type SvKey = Callable[[str], int]

_sessionmaker: AsyncSessionMaker | None = None


def _own_sessionmaker() -> AsyncSessionMaker:
  global _sessionmaker
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  return _sessionmaker


async def _ranks(session: AsyncSession, values: list[str]) -> dict[str, int]:
  rows = await session.execute(
    text('SELECT s, dense_rank() OVER (ORDER BY s COLLATE "sv-SE-x-icu") AS r FROM unnest(CAST(:values AS text[])) AS s'),
    {"values": values},
  )
  return {s: int(r) for s, r in rows.all()}


async def sv_key(values: Iterable[str], session: AsyncSession | None = None) -> SvKey:
  """A sort key that orders `values` as localeCompare(…, 'sv') does. Without a session (a caller with no database
  work of its own, such as the onboarding company search) one short read runs on a session of its own."""
  distinct = sorted(set(values))
  if not distinct:
    return lambda _s: 0
  if session is not None:
    ranks = await _ranks(session, distinct)
  else:
    async with _own_sessionmaker()() as own:
      ranks = await _ranks(own, distinct)
  return lambda s: ranks.get(s, 0)
