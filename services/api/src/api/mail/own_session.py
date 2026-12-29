"""A database session of the mail service's own. Accounted's mail search used a service client of its own, never the caller's: a
search works across parallel mailboxes, and what a disconnect wrote stays whatever the caller does after it."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.common.db.postgres import create_async_engine, create_async_sessionmaker
from api.worker import SQLAlchemyMiddleware

_sessionmaker: async_sessionmaker[AsyncSession] | None = None


@asynccontextmanager
async def own_session() -> AsyncIterator[AsyncSession]:
  """Committed when the block ends: the worker's in an actor, else one from an engine this module creates once (the worker's
  middleware never boots in the API process)."""
  global _sessionmaker
  try:
    opened = SQLAlchemyMiddleware.get_async_session()
  except RuntimeError:
    if _sessionmaker is None:
      _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
    opened = _sessionmaker()
  async with opened as session:
    yield session
    await session.commit()
