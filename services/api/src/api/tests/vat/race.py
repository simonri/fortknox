"""Transactions that really overlap and commit, on the `scratch_url` database."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

type Work = Callable[[AsyncSession], Awaitable[Any]]


async def committed(url: str, *works: Work) -> list[Any]:
  """Run each work in a session of its own, all at once, and commit it. Answers each one's result or exception; a lone
  work (a seed) raises its own."""
  engine = create_async_engine(url, poolclass=NullPool)

  async def run(work: Work) -> Any:
    async with AsyncSession(engine, expire_on_commit=False) as session, session.begin():
      return await work(session)

  try:
    return await asyncio.gather(*(run(work) for work in works), return_exceptions=len(works) > 1)
  finally:
    await engine.dispose()
