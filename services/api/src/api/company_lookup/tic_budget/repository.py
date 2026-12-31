"""The shared response cache's queries (external_call_cache). The budget counters' are api.rate_limit.external_call_budget's."""

from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from api.models.platform import ExternalCallCache


class ExternalCallCacheRepository:
  def __init__(self, session: AsyncSession, provider: str) -> None:
    self.session = session
    self.provider = provider

  async def unexpired(self, cache_key: str, now: datetime) -> tuple[Any] | None:
    """The cached response in a 1-tuple, or None when there is no row."""
    c = ExternalCallCache
    row = (
      await self.session.execute(select(c.response).where(c.provider == self.provider, c.cache_key == cache_key, c.expires_at > now))
    ).one_or_none()
    return (row.response,) if row is not None else None

  async def upsert(self, cache_key: str, response: Any, *, fetched_at: datetime, expires_at: datetime) -> None:
    values = {"response": response, "fetched_at": fetched_at, "expires_at": expires_at}
    statement = insert(ExternalCallCache).values(provider=self.provider, cache_key=cache_key, **values)
    await self.session.execute(statement.on_conflict_do_update(index_elements=["provider", "cache_key"], set_=values))

  async def delete_expired(self, now: datetime) -> None:
    await self.session.execute(delete(ExternalCallCache).where(ExternalCallCache.provider == self.provider, ExternalCallCache.expires_at < now))
