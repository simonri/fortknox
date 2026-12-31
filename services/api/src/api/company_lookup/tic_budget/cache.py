"""Shared cache of successful Lens answers (port of src/lib/tic-budget/cache.ts), so every process reuses a call any of them already paid
for. Keyed by the SHA-256 of the endpoint, which carries every parameter.

Only successful answers are written: errors, rate-limit answers and 404s never are, so a company registered today is not hidden behind
yesterday's miss. Best effort: a failed read is a miss and a failed write is nothing. TTL 24 h (FORTKNOX_TIC_CACHE_TTL_HOURS): registry data
changes on filing cycles measured in days."""

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import DBAPIError

from api.accounts.ops import db_message, sqlstate
from api.common.db.postgres import AsyncSessionMaker
from api.common.js_json import js_to_number
from api.common.logger import create_logger
from api.company_lookup.tic_budget.budget import TIC_PROVIDER
from api.company_lookup.tic_budget.repository import ExternalCallCacheRepository
from api.company_lookup.tic_budget.sessions import tic_budget_sessions
from api.settings import settings

log = create_logger("tic-budget.cache")


@dataclass(frozen=True, slots=True)
class TicCacheHit:
  value: Any


def _ttl() -> timedelta:
  hours = js_to_number(settings.TIC_CACHE_TTL_HOURS)
  return timedelta(hours=hours if math.isfinite(hours) and hours > 0 else 24)


def tic_cache_key(endpoint: str) -> str:
  return hashlib.sha256(endpoint.encode()).hexdigest()


async def read_tic_response_cache(endpoint: str, sessions: AsyncSessionMaker | None = None, now: datetime | None = None) -> TicCacheHit | None:
  """The unexpired shared answer, or None for a miss."""
  maker = sessions or tic_budget_sessions()
  if maker is None:
    return None
  try:
    async with maker() as session:
      found = await ExternalCallCacheRepository(session, TIC_PROVIDER).unexpired(tic_cache_key(endpoint), now or datetime.now(UTC))
  except DBAPIError:
    return None
  except Exception as error:
    log.warn("tic cache read threw, treated as a miss", {"message": str(error)})
    return None
  return TicCacheHit(found[0]) if found is not None else None


async def write_tic_response_cache(endpoint: str, value: Any, sessions: AsyncSessionMaker | None = None, now: datetime | None = None) -> None:
  maker = sessions or tic_budget_sessions()
  if maker is None or value is None:
    return
  at = now or datetime.now(UTC)
  try:
    async with maker() as session:
      repository = ExternalCallCacheRepository(session, TIC_PROVIDER)
      await repository.upsert(tic_cache_key(endpoint), value, fetched_at=at, expires_at=at + _ttl())
      await session.commit()
      # Purge what has expired, so the table holds at most one TTL of answers.
      await repository.delete_expired(at)
      await session.commit()
  except DBAPIError as error:
    log.warn("tic cache write failed", {"code": sqlstate(error), "message": db_message(error)})
  except Exception as error:
    log.warn("tic cache write threw", {"message": str(error)})
