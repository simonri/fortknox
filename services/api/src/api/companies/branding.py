"""Brand resolution for white-label domains (partial port of src/lib/branding/resolve.ts and team-brands.ts, ported
early by tenancy.api.01: the resolvers and the cache; the chrome/colour helpers come with tenancy.api.02).

Resolvers against the small `brands` table:

  - resolve_brand_by_host(host):        what the screen shows (the request host)
  - resolve_brand_for_company(id):      what outbound artifacts carry, via companies.team_id -> brands.team_id
  - resolve_brand_for_team(team_id):    a byrå team's brand (brands.team_id is unique)
  - resolve_brands_for_teams(ids):      the (domain, app name) of several teams' brands at once

They bypass tenancy by design (anonymous visitors on a brand domain need the brand before login), so with no session
given they read through a session of their own (Accounted's cookieless service client). Results are cached
in-memory per key for 60 s; unknown hosts and brandless companies are cached too. A failed lookup is not cached.
"""

import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.common.db.postgres import AsyncSessionMaker
from api.settings import settings



@dataclass(frozen=True, slots=True)
class Brand:
  """Brand: the mirror of a public.brands row (a byrå team's white label)."""

  id: str
  team_id: str
  domain: str
  app_name: str
  logo_url: str | None
  brand_color: str
  chrome_color: str | None
  font_key: str
  support_email: str
  auth_email_from: str | None
  sender_domain: str | None
  sender_domain_status: Literal["unverified", "pending", "verified", "failed"]
  resend_domain_id: str | None
  # 'invite_only' arms the signup gate.
  signup_mode: Literal["open", "invite_only"] = "open"
  # Square tab icon; the layout prefers it over logo_url for rel="icon".
  favicon_url: str | None = None


CACHE_TTL_SECONDS = 60.0

_cache: dict[str, tuple[Brand | None, float]] = {}

_sessionmaker: AsyncSessionMaker | None = None


class _NoSession(Exception):
  """Tests without a session: Accounted's service client had no database under NODE_ENV=test either."""


@asynccontextmanager
async def _reader(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
  global _sessionmaker
  if session is not None:
    yield session
    return
  if settings.is_testing():
    raise _NoSession
  if _sessionmaker is None:
    from api.common.db.postgres import create_async_sessionmaker
    from api.postgres import create_async_engine

    _sessionmaker = create_async_sessionmaker(create_async_engine("app"))
  async with _sessionmaker() as own:
    yield own


def _read_cache(key: str) -> tuple[Brand | None] | None:
  entry = _cache.get(key)
  if entry is None:
    return None
  if entry[1] <= time.monotonic():
    del _cache[key]
    return None
  return (entry[0],)


def _write_cache(key: str, value: Brand | None) -> None:
  _cache[key] = (value, time.monotonic() + CACHE_TTL_SECONDS)


def clear_brand_cache() -> None:
  """Drop every cached resolution (the writes of the brand settings routes call it, as do tests)."""
  _cache.clear()
  _team_ref_cache.clear()


def _map_row(row: Any) -> Brand:
  return Brand(
    id=str(row.id),
    team_id=str(row.team_id),
    domain=row.domain,
    app_name=row.app_name,
    logo_url=row.logo_url,
    favicon_url=row.favicon_url,
    brand_color=row.brand_color,
    chrome_color=row.chrome_color,
    font_key=row.font_key,
    support_email=row.support_email,
    auth_email_from=row.auth_email_from,
    sender_domain=row.sender_domain,
    sender_domain_status=row.sender_domain_status,
    resend_domain_id=row.resend_domain_id,
    # Anything but the explicit invite_only value reads as 'open'.
    signup_mode="invite_only" if row.signup_mode == "invite_only" else "open",
  )


def normalize_host(host: str) -> str:
  """A Host header value in the shape stored in brands.domain: lowercase hostname, no port, no trailing dot."""
  h = host.strip().lower()
  colon = h.find(":")
  if colon != -1:
    h = h[:colon]
  return h.rstrip(".")


@dataclass(frozen=True, slots=True)
class BrandLookup:
  brand: Brand | None
  lookup_failed: bool


async def resolve_brand_result_by_host(host: str, *, session: AsyncSession | None = None) -> BrandLookup:
  """Brand resolution that tells "this host has no brand" apart from "the lookup itself failed", for callers that
  enforce a security decision on the result."""
  normalized = normalize_host(host)
  if not normalized:
    return BrandLookup(None, False)
  key = f"host:{normalized}"
  hit = _read_cache(key)
  if hit is not None:
    return BrandLookup(hit[0], False)
  try:
    async with _reader(session) as reader:
      row = (await reader.execute(text("SELECT * FROM brands WHERE domain = :d"), {"d": normalized})).one_or_none()
  except _NoSession:
    return BrandLookup(None, False)
  except Exception:
    return BrandLookup(None, True)
  brand = _map_row(row) if row is not None else None
  _write_cache(key, brand)
  return BrandLookup(brand, False)


async def resolve_brand_by_host(host: str, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand serving `host`, or None for unknown hosts (the canonical domain included)."""
  return (await resolve_brand_result_by_host(host, session=session)).brand


async def resolve_brand_for_company(company_id: UUID | str, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand a company's outbound artifacts carry; None when the company does not exist, has no team, or its team
  has no brand. Host-independent and cron-safe."""
  if not company_id:
    return None
  key = f"company:{company_id}"
  hit = _read_cache(key)
  if hit is not None:
    return hit[0]
  try:
    async with _reader(session) as reader:
      team_id = (await reader.execute(text("SELECT team_id FROM companies WHERE id = CAST(:c AS uuid)"), {"c": str(company_id)})).scalar_one_or_none()
      if team_id is None:
        _write_cache(key, None)
        return None
      row = (await reader.execute(text("SELECT * FROM brands WHERE team_id = :t"), {"t": team_id})).one_or_none()
  except _NoSession:
    return None
  except Exception:
    return None
  brand = _map_row(row) if row is not None else None
  _write_cache(key, brand)
  return brand


async def resolve_brand_for_team(team_id: UUID | str, *, session: AsyncSession | None = None) -> Brand | None:
  """The brand owned by a team, or None for a brandless team."""
  if not team_id:
    return None
  key = f"team:{team_id}"
  hit = _read_cache(key)
  if hit is not None:
    return hit[0]
  try:
    async with _reader(session) as reader:
      row = (await reader.execute(text("SELECT * FROM brands WHERE team_id = CAST(:t AS uuid)"), {"t": str(team_id)})).one_or_none()
  except _NoSession:
    return None
  except Exception:
    return None
  brand = _map_row(row) if row is not None else None
  _write_cache(key, brand)
  return brand


# ── team-brands.ts ───────────────────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TeamBrandRef:
  domain: str
  app_name: str


_team_ref_cache: dict[str, tuple[TeamBrandRef | None, float]] = {}


async def resolve_brands_for_teams(team_ids: Iterable[UUID | str | None], *, session: AsyncSession | None = None) -> dict[str, TeamBrandRef]:
  """Each given team's brand (domain, app name), teams without a brand left out. One query for the cache misses; a
  failed read answers with what the cache had (best effort: callers treat a missing entry as "no brand")."""
  now = time.monotonic()
  result: dict[str, TeamBrandRef] = {}
  misses: list[str] = []
  for team_id in dict.fromkeys(str(t) for t in team_ids if t):
    entry = _team_ref_cache.get(team_id)
    if entry is not None and entry[1] > now:
      if entry[0] is not None:
        result[team_id] = entry[0]
      continue
    misses.append(team_id)
  if not misses:
    return result
  try:
    async with _reader(session) as reader:
      rows = (
        await reader.execute(
          text("SELECT team_id::text AS team_id, domain, app_name FROM brands WHERE team_id::text IN :ids").bindparams(bindparam("ids", expanding=True)),
          {"ids": misses},
        )
      ).all()
  except Exception:
    return result
  found = {row.team_id: TeamBrandRef(row.domain, row.app_name) for row in rows}
  expires_at = time.monotonic() + CACHE_TTL_SECONDS
  for team_id in misses:
    value = found.get(team_id)
    _team_ref_cache[team_id] = (value, expires_at)
    if value is not None:
      result[team_id] = value
  return result
